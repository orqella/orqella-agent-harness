"""Hub-owned next-turn queue. Never replay unsent prompts from disk on startup."""
import threading
import uuid


class TurnQueue:
    def __init__(self, manager, session_id):
        self.manager = manager
        self.session_id = session_id
        self.lock = threading.RLock()
        self.items = []
        self.paused = ""
        self.revision = 0
        self.seen = {}
        self.sending = None
        self.stopping = False
        self.published = {"revision": 0, "paused": "", "items": []}

    def snapshot(self):
        return self.published

    def _publish(self):
        # No image bytes in session lists or broadcasts.
        self.revision += 1
        state = {"revision": self.revision, "paused": self.paused, "items": [
            {"id": item["id"], "text": item["text"], "image": bool(item["images"])}
            for item in self.items
        ]}

        with self.manager.lock:
            self.published = state
            self.manager._broadcast(self.session_id, {"type": "queue", "queue": state})
        return state

    def _busy(self):
        row = self.manager.get(self.session_id)
        return row["status"] in {"starting", "working", "waiting"} or bool(self.sending)

    @staticmethod
    def _check_size(items):
        size = sum(len(item["text"].encode()) + sum(len(i["data"]) for i in item["images"])
                   for item in items)
        if len(items) > 20 or size > 16 * 1024 * 1024:
            raise ValueError("follow-up queue is full")

    def submit(self, body):
        text = str(body.get("text") or "").strip()
        images = body.get("images") or []
        if not text and not images:
            raise ValueError("a prompt or image is required")
        if not isinstance(images, list) or any(
            not isinstance(i, dict) or not isinstance(i.get("data"), str) or not i["data"]
            or not isinstance(i.get("mimeType", "image/png"), str) for i in images
        ):
            raise ValueError("invalid images")
        client_id = str(body.get("client_id") or uuid.uuid4().hex)
        if len(client_id) > 128:
            raise ValueError("invalid message ID")
        item = {"text": text, "images": images, "id": client_id}
        steer = body.get("steer") is True
        with self.lock:
            if client_id in self.seen:
                return {"queued": self.seen[client_id], "duplicate": True, "queue": self.snapshot()}
            row = self.manager.get(self.session_id)
            features = self.manager.features(row)
            if images and not features["image"]:
                raise ValueError("this agent does not accept image prompts")
            if features["read_only"]:
                raise ValueError("this session is read-only; start a new session")
            if steer:
                if (not features["steer"] or row["status"] != "working" or self.stopping
                        or row.get("phase") == "reconnecting"):
                    raise ValueError("this turn cannot accept steering")
                return self._deliver(item, True)
            elif self._busy() or self.items:
                self._check_size([*self.items, item])
                self.items.append(item)
                self.seen[client_id] = True
                if self.stopping or row.get("phase") == "reconnecting":
                    self.paused = "Last turn stopped. Review before sending."
                return {"queued": True, "queue": self._publish()}
            self.stopping = False
            self.paused = ""
            return self._deliver(item)

    def _deliver(self, item, steer=False):
        self.sending = item
        try:
            result = self.manager.prompt(self.session_id, item["text"], item["images"], steer=steer)
            self.seen[item["id"]] = False
            while len(self.seen) > 512:
                del self.seen[next(iter(self.seen))]
            return {**result, "queued": False}
        finally:
            self.sending = None

    def complete(self, success):
        # Never execute the next HTTP request on a service reader thread.
        if not self.items or self.manager.closing:
            return

        def advance():
            with self.lock:
                if not self.items or self.manager.closing:
                    return
                if not success or self.stopping:
                    self.paused = "Last turn stopped. Review before sending."
                    self._publish()
                elif not self.paused:
                    self._advance()
        threading.Thread(target=advance, name="next-turn", daemon=True).start()

    def _advance(self):
        if not self.items or self.manager.closing or self.session_id not in self.manager.sessions or self._busy():
            return
        item = self.items.pop(0)
        try:
            result = self._deliver(item)
        except Exception:
            # Delivery may be ambiguous. Never retry it automatically.
            self.items.insert(0, item)
            self.paused = "Delivery unconfirmed. Check the conversation before retrying."
        else:
            # Synchronous configuration commands do not start a turn.
            if result.get("immediate") and self.items:
                self.complete(True)
        self._publish()

    def change(self, body):
        with self.lock:
            if body.get("revision") != self.revision:
                raise ValueError("the queue changed on another device; review it and try again")
            action = body.get("action")
            if action == "resume":
                if not self.paused or not self.items:
                    raise ValueError("there is no paused queue")
                if self._busy():
                    raise ValueError("wait for the running turn to stop")
                self.stopping = False
                self.paused = ""
                self._advance()
                return self.snapshot()
            item = next((i for i in self.items if i["id"] == body.get("id")), None)
            if not item:
                raise ValueError("that message is no longer queued")
            if action == "remove":
                self.items.remove(item)
                self.seen.pop(item["id"], None)
                if not self.items:
                    self.paused = ""
            elif action == "edit":
                text = str(body.get("text") or "").strip()
                if not text and not item["images"]:
                    raise ValueError("a prompt or image is required")
                self._check_size([{**i, "text": text} if i is item else i for i in self.items])
                item["text"] = text
            else:
                raise ValueError("unknown queue action")
            return self._publish()
