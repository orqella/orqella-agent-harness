"""ACP v1 feature state. Nothing here is shared between agent processes."""
import json
import math
import os
import re
import threading
from datetime import date, datetime


def _choices(field):
    if field.get("enum") is not None:
        return field["enum"]
    options = field.get("oneOf")
    if options is None:
        options = field.get("anyOf")
    if options is not None:
        if not isinstance(options, list) or not all(isinstance(o, dict) for o in options):
            raise ValueError("invalid form choices")
        return [o.get("const") for o in options]
    return None


def validate_schema(schema):
    """Only ACP's flat, primitive form subset can be delegated to the UI."""
    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise ValueError("expected an object form")
    fields = schema.get("properties")
    required = schema.get("required")
    if not isinstance(fields, dict) or (required is not None and (
        not isinstance(required, list) or not all(isinstance(k, str) and k in fields for k in required)
    )):
        raise ValueError("invalid form properties")
    for field in fields.values():
        if not isinstance(field, dict) or field.get("type") not in (
            "string", "integer", "number", "boolean", "array"
        ):
            raise ValueError("unsupported form field")
        multi = field["type"] == "array"
        items = field.get("items") if multi else field
        if not isinstance(items, dict):
            raise ValueError("invalid form items")
        choices = _choices(items)
        if multi or choices is not None:
            if not isinstance(choices, list) or not choices or not all(isinstance(c, str) for c in choices):
                raise ValueError("expected a list of string choices")
        for key in ("minLength", "maxLength", "minItems", "maxItems", "minimum", "maximum"):
            bound = field.get(key)
            if bound is not None and type(bound) not in (int, float):
                raise ValueError("invalid form bounds")
        if field.get("format") not in (None, "email", "uri", "date", "date-time"):
            raise ValueError("unsupported form format")
        # Do not execute an arbitrary agent-supplied regular expression in
        # the sidecar. The browser can present the pattern constraint.
        if field.get("pattern") is not None and not isinstance(field["pattern"], str):
            raise ValueError("invalid form pattern")


def _valid_format(value, fmt):
    if fmt == "email":
        return bool(re.fullmatch(r"[^@\s]+@[^@\s]+", value))
    if fmt == "uri":
        return bool(re.fullmatch(r"[a-zA-Z][a-zA-Z0-9+.-]*:\S+", value))
    if fmt == "date":
        return date.fromisoformat(value).isoformat() == value
    if fmt == "date-time":
        return datetime.fromisoformat(value).tzinfo is not None
    return True


def validate_form_response(schema, decision):
    """Return the wire response or raise ValueError before waking the waiter."""
    action = decision.get("action") if isinstance(decision, dict) else None
    if action in ("cancel", "decline"):
        return {"action": action}
    if action != "accept":
        raise ValueError("invalid form action")
    validate_schema(schema)
    fields = schema["properties"]
    values = decision.get("content")
    if values is None:
        values = {}
    if not isinstance(values, dict) or values.keys() - fields.keys():
        raise ValueError("unknown form fields")
    for key in schema.get("required") or []:
        if key not in values:
            raise ValueError(f"{key} is required")
    for key, value in values.items():
        field = fields[key]
        kind = field["type"]
        if kind == "boolean":
            valid = type(value) is bool
        elif kind in ("number", "integer"):
            valid = type(value) is int or (kind == "number" and type(value) is float and math.isfinite(value))
            if valid:
                valid = (field.get("minimum") is None or value >= field["minimum"]) and (
                    field.get("maximum") is None or value <= field["maximum"]
                )
        else:
            multi = kind == "array"
            choices = _choices(field["items"] if multi else field)
            valid = isinstance(value, list if multi else str)
            if valid:
                unit = "Items" if multi else "Length"
                maximum = field.get("max" + unit)
                valid = len(value) >= (field.get("min" + unit) or 0) and (
                    maximum is None or len(value) <= maximum
                )
                if multi:
                    valid = valid and all(v in choices for v in value) and len(set(value)) == len(value)
                else:
                    valid = valid and (choices is None or value in choices) and _valid_format(value, field.get("format"))
        if not valid:
            raise ValueError(f"invalid value for {key}")
    return {"action": "accept", "content": values}


class Routes:
    """One connection generation's active session tree and in-flight setup.

    Use the host's short-held state lock for publication, never across an RPC
    or a user wait. The stdio reader establishes replay boundaries in order.
    """

    def __init__(self, connection):
        self.connection = connection
        self.host = connection.host
        self.lock = getattr(self.host, "lock", threading.RLock())
        self.ready = threading.Condition(self.lock)
        self.delivery = threading.RLock()
        self.children = {}
        self.loading = {}
        self.creating = 0
        self.unbound = set()
        self.binding = False
        self.early = []
        self.early_bytes = 0
        self.interactions = {}
        self.plans = {}
        self.notices = {}

    def root(self, sid):
        return self.children.get(sid, {}).get("root", sid)

    def row(self, sid):
        conn = self.connection
        root = self.root(sid)
        if (not sid or root in self.unbound or conn._closed.is_set()
                or self.host.connections.get(conn.entry["id"]) is not conn or root not in conn.sessions):
            return None
        binding = conn.sessions[root]
        if "local_id" not in binding:
            row = self.host.find_by_harness_session(root, conn.entry["id"])
            if row:
                binding["local_id"] = row["id"]
            return row
        # Do not rescan the entire history on every chunk or silently transfer
        # ownership to a different local row when the first one disappears.
        row = self.host.sessions.get(binding["local_id"])
        if row and row["harness"] == conn.entry["id"] and row.get("harness_session_id") == root:
            return row
        return None

    def wait_for_binding(self, sid):
        # Only a request worker can wait. A request immediately following
        # session/new must not land on an old row with a recycled upstream ID.
        with self.ready:
            self.ready.wait_for(lambda: self.connection._closed.is_set()
                                or not (self.creating or self.unbound or self.binding)
                                or self.row(sid) is not None, timeout=2)

    def tags(self, sid):
        child = self.children.get(sid)
        return {"child_id": sid, "child_title": child.get("title") or sid} if child else {}

    def announce(self, parent, update):
        sid = update.get("sessionId")
        if not isinstance(sid, str) or not sid or sid == parent:
            return None
        child = self.children.get(sid)
        if child is None:
            if sid in self.connection.sessions or self.host.find_by_harness_session(sid, self.connection.entry["id"]):
                return None
            child = self.children[sid] = {"root": self.root(parent), "parent": parent}
        elif child["parent"] != parent:
            return None
        replay = self.loading.get(child["root"]) == "load"
        for field in ("title", "description", "cwd", "additionalDirectories", "state", "capabilities"):
            if field in update and not (replay and field in ("state", "capabilities")):
                child[field] = update[field]
        state = child.get("state")
        if not isinstance(state, dict):
            state = {}
        if "state" in update and state.get("state") == "idle" and state.get("stopReason") == "cancelled":
            self.cancel(sid)
        return {
            "type": "subagent", **self.tags(sid), "parent_id": parent,
            "description": child.get("description") or "", "status": state.get("state") or "unknown",
            "stop_reason": state.get("stopReason"), "error": state.get("error"),
            "historical": replay,
        }

    def workspace(self, sid):
        """Inherit cwd and additional roots separately, never widen a grant."""
        chain = []
        while sid in self.children:
            child = self.children[sid]
            chain.append(child)
            sid = child["parent"]
        roots = self.connection.sessions.get(sid, {}).get("roots") or []
        if not roots:
            return []
        cwd, extra = roots[0], roots[1:]
        for child in reversed(chain):
            if child.get("cwd") is not None:
                cwd = child["cwd"]
            if child.get("additionalDirectories") is not None:
                extra = child["additionalDirectories"]
            if not isinstance(extra, list):
                return []
            paths = [cwd, *extra]
            if not all(isinstance(p, str) and os.path.isabs(p) for p in paths):
                return []
            paths = [os.path.realpath(p) for p in paths]
            if not all(any(os.path.commonpath([p, root]) == root for root in roots) for p in paths):
                return []
            roots = paths
        return list(roots)

    def cancel(self, sid=None, *, descendants=False):
        with self.lock:
            self.ready.notify_all()
            for session, event in self.interactions.values():
                if sid is None or session == sid or (descendants and self.root(session) == sid):
                    event.set()

    def forget(self, sid):
        with self.lock:
            self.cancel(sid, descendants=True)
            for session in [sid, *(key for key, child in self.children.items() if child["root"] == sid)]:
                self.children.pop(session, None)
                self.plans.pop(session, None)
                self.notices.pop(session, None)
            self.loading.pop(sid, None)
            self.unbound.discard(sid)
            self.connection.sessions.pop(sid, None)

    def receive(self, sid, update, size=None):
        if not isinstance(sid, str) or not sid or not isinstance(update, dict):
            return
        with self.delivery, self.lock:
            if self.root(sid) in self.connection.sessions and self.root(sid) not in self.unbound:
                try:
                    self.host.update(sid, update, connection=self.connection)
                except (ValueError, TypeError, AttributeError, KeyError, OverflowError) as error:
                    self.host.log(f"ignoring invalid session/update: {error}")
            elif self.creating or self.unbound:
                # session/new can send notifications before its response and
                # again before the caller publishes the corresponding local row.
                if size is None:
                    size = len(json.dumps(update))
                if len(self.early) < 2048 and self.early_bytes + size <= 8 * 1024 * 1024:
                    self.early.append((sid, update, size))
                    self.early_bytes += size

    def bind(self, sid):
        # Keep live notifications in order while letting unrelated sessions
        # acquire the manager lock between buffered updates.
        with self.delivery:
            with self.lock:
                self.unbound.discard(sid)
                self.row(sid)
                backlog, self.early = self.early, []
                self.early_bytes = 0
                self.binding = True
            try:
                for session, update, size in backlog:
                    self.receive(session, update, size)
            finally:
                with self.ready:
                    self.binding = False
                    self.ready.notify_all()

    def plan(self, sid, update):
        kind = update["sessionUpdate"]
        plan = update.get("plan") if kind == "plan_update" else update
        if not isinstance(plan, dict):
            return None
        key = plan.get("planId") or ""
        if kind != "plan" and (not key or not isinstance(key, str)):
            return None
        known = self.plans.setdefault(sid, set())
        removed = kind == "plan_removed"
        if removed:
            if key not in known:
                return None
            known.discard(key)
        else:
            known.add(key)
        return {
            "type": "plan", "plan_id": key, "removed": removed,
            "entries": [{k: item.get(k) for k in ("content", "priority", "status")}
                        for item in plan.get("entries") or [] if isinstance(item, dict)],
            "markdown": str(plan.get("content") or "")[:200000] if plan.get("type") == "markdown" else "",
            "path": plan.get("path"),
        }

    def notice(self, sid, update):
        """Fold persistent compactions and session messages by session and ID."""
        kind = update["sessionUpdate"]
        compact = kind.startswith("compaction_")
        key = update.get("compactionId" if compact else "messageId")
        if not isinstance(key, str) or not key:
            return None
        entity = "compaction" if compact else "session_message"
        state = self.notices.setdefault(sid, {}).setdefault((entity, key), {})
        if compact:
            state.setdefault("status", "in_progress")
        for field in ("status", "error") if compact else (
            "senderSessionId", "recipientSessionId", "senderMessageId", "recipientMessageId"
        ):
            if field in update:
                state[field] = update[field]
        content = "summary" if compact else "content"
        if kind.endswith("_chunk"):
            block = update.get("content") or {}
            state["text"] = (state.get("text", "") + str(block.get("text") or ""))[:200000]
        elif content in update:
            state["text"] = "".join(str(block.get("text") or "") for block in update[content] or []
                                    if isinstance(block, dict))[:200000]
        title = "Session message"
        if compact:
            title = "Context compaction: " + str(state["status"]).replace("_", " ")
        return {
            "type": "notice", "notice_id": f"{entity}:{key}",
            "update": {"title": title, "message": state.get("error") or state.get("text") or "",
                       "sessionUpdate": entity, "compactionId" if compact else "messageId": key,
                       **{name: value for name, value in state.items() if name != "text"}},
        }
