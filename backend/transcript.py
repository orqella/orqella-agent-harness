"""Bounded, backwards reads of the existing append-only JSONL format."""
import json
import os
import queue
import threading


PAGE_BYTES = 512 * 1024
LIVE_ONLY = {"queue", "queued", "queue_update", "permission_request",
             "question_request", "question_resolved", "form_request", "form_resolved",
             "permissions", "pending"}


class ServiceOverlap:
    """Subtract only identifiable replay content from queued provider updates."""

    def __init__(self, replay):
        self.text = {}
        self.finished = set()
        for item in replay:
            if item.get("type") == "message" and item.get("role") in ("agent", "thought"):
                self.text[item.get("message_id")] = (item.get("content") or {}).get("text") or ""
            if item.get("type") == "tool_call" and item.get("status") in ("completed", "failed"):
                self.finished.add(item.get("call_id"))

    def bind(self, event, session_id, chunks):
        """Keep the matching prefix on the adapter's in-flight text segment."""
        kind = event["type"]
        data = event["data"]
        _, message, segment, ordinal = key = chunk_key(session_id, kind, data)
        previous = self.text.get(f"{message}:{segment}:{ordinal}")
        if previous and message:
            chunks.setdefault(key, {}).setdefault("snapshot", previous)


def chunk_key(session_id, kind, data):
    segment = "text" if kind.startswith("session.text.") else "reason"
    return (session_id, str(data.get("assistantMessageID") or ""), segment, str(data.get("ordinal") or 0))


def trim_snapshot(chunk, kind, data):
    """A queued text segment can finish on the live side of the cutover."""
    previous = chunk.get("snapshot")
    if not previous:
        return
    if kind.endswith(".ended"):
        data["text"] = str(data.get("text") or "").removeprefix(previous)
    elif kind.endswith(".delta"):
        delta = str(data.get("delta") or "")
        offset = chunk.get("offset", 0)
        count = min(len(delta), len(previous) - offset)
        if count and previous.startswith(delta[:count], offset):
            chunk["offset"] = offset + count
            data["delta"] = delta[count:]
        else:
            chunk["offset"] = len(previous)


class Subscriber(queue.Queue):
    """Overflow invalidates the entire stream, including unsequenced controls."""

    def __init__(self, generation, capacity=2048):
        super().__init__(maxsize=capacity)
        self.generation = generation
        self.invalid = False
        self.writer = threading.Lock()

    def put_nowait(self, event):
        with self.writer:
            if self.invalid:
                return
            if event.get("type") != "resync":
                try:
                    return super().put_nowait(event)
                except queue.Full:
                    pass
            self.invalid = True
            while True:
                try:
                    self.get_nowait()
                except queue.Empty:
                    break
            super().put_nowait({"type": "resync"})


def reverse_rows(handle, end, *, defer_history=False):
    """Yield (byte offset, length, event), including lines larger than a block."""
    pieces = []
    while end:
        start = max(0, end - 65536)
        handle.seek(start)
        block = handle.read(end - start)
        right = len(block)
        while right > 0:
            left = block.rfind(b"\n", 0, right) + 1
            pieces.append(block[left:right])
            if not left and start:
                break
            line = b"".join(reversed(pieces))
            pieces.clear()
            right = left - 1
            if not line:
                continue
            # A provider page can be a multi-MB single line. Only its offset
            # matters here; decode that batch when the reader reaches it.
            if defer_history and b'"type":"history","events":[' in line[:160]:
                yield start + left, len(line), {"type": "history"}
                continue
            try:
                event = json.loads(line)
            except ValueError:
                continue  # Truncated final write or a damaged legacy record.
            if isinstance(event, dict):
                yield start + left, len(line), event
        end = start


def last_sequence(path):
    try:
        with open(path, "rb") as handle:
            for _, _, event in reverse_rows(handle, handle.seek(0, os.SEEK_END)):
                try:
                    return int(event["seq"])
                except (KeyError, TypeError, ValueError):
                    continue
    except OSError:
        pass
    return 0


def _records(handle, size, end, history, index):
    # Provider pages were appended *after* the conversation as "history"
    # batches, newest page first. Visit those in file order only once we
    # reach the beginning of the regular timeline.
    for offset, length, event in reverse_rows(handle, end, defer_history=True):
        kind = event.get("type")
        if kind == "reset":
            break
        if kind == "history":
            history = offset
        elif kind not in LIVE_ONLY:
            yield (offset + length, history, -1), length, event

    if history < 0:
        return
    handle.seek(history)
    while handle.tell() < size:
        offset = handle.tell()
        line = handle.readline(size - offset)
        if not line:
            break
        if b'"history"' not in line:
            continue
        try:
            batch = json.loads(line)
        except ValueError:
            continue
        if not isinstance(batch, dict) or batch.get("type") != "history":
            continue
        rows = batch.get("events")
        if not isinstance(rows, list):
            continue
        high = len(rows) - 1 if index < 0 else min(index, len(rows) - 1)
        index = -1
        for i in range(high, -1, -1):
            event = rows[i]
            if isinstance(event, dict) and event.get("type") not in LIVE_ONLY:
                yield (0, offset, i), len(json.dumps(event)), event


def _text_key(event):
    content = event.get("content")
    if (event.get("type") == "message" and isinstance(content, dict)
            and content.get("type") == "text" and isinstance(content.get("text"), str)):
        return (event.get("role"), event.get("message_id") or "", event.get("turn_id"),
                event.get("client_id"), event.get("parent_id"), event.get("child_id"))
    return None


def _compact_tool(event):
    """Drop a duplicate service representation, never unique output or patches."""
    if event.get("type") != "tool_call" or not isinstance(event.get("raw_output"), str):
        return
    texts = []
    for item in event.get("content") or []:
        if isinstance(item, dict) and item.get("type") == "content":
            content = item.get("content")
            if isinstance(content, dict) and content.get("type") == "text":
                texts.append(str(content.get("text") or ""))
    if texts and "\n".join(texts) == event["raw_output"]:
        event["raw_output"] = None


def page(handle, size, generation, last_seq, limit, before):
    """A cursor pins the upper bound across concurrent appends and older pages."""
    limit = max(1, min(int(limit), 200))
    end, history, index = size, -1, -1
    if before:
        try:
            epoch, *values = before.split(".")
            bound, end, history, index = map(int, values)
            if (epoch != generation or not 0 <= end <= bound <= size
                    or not -1 <= history < bound or index < -1):
                raise ValueError
        except (ValueError, AttributeError):
            raise ValueError("invalid or expired transcript cursor") from None
        size = bound

    events = []
    cursor = ""
    key = None
    chunks = []
    used = 0

    def flush():
        if chunks:
            events[-1]["content"]["text"] = "".join(reversed(chunks))
            chunks.clear()

    for position, length, event in _records(handle, size, end, history, index):
        current = _text_key(event)
        merge = current is not None and key == current
        if merge:
            length = len(event["content"]["text"].encode("utf-8", "replace"))
        if events and (used + length > PAGE_BYTES or (not merge and len(events) >= limit)):
            cursor = ".".join(map(str, (generation, size, *position)))
            break
        if not merge:
            flush()
            _compact_tool(event)
            events.append(event)
            key = current
        if current:
            chunks.append(event["content"]["text"])
        used += length
    flush()
    events.reverse()
    return {"events": events, "last_seq": last_seq, "generation": generation, "before": cursor}
