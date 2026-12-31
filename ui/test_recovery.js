const assert = require("node:assert/strict");
const test = require("node:test");
global.window = {};
require("./recovery.js");
const { decode, writer, same } = window.HarnessRecovery;
const row = { id: "one", harness: "fixture", upstream: "upstream", cwd: "/work",
  text: "Unsent", image: null, pending: [] };

test("saved conversations require matching identity and complete valid pending messages", () => {
  const state = { selected: "one", conversations: [row] };
  assert.equal(decode(state), state);
  assert.equal(same(row, { id: "one", harness: "fixture", harness_session_id: "upstream", cwd: "/work" }), true);
  for (const change of [{ harness: "other" }, { cwd: "/different" }, { harness_session_id: "other" }]) {
    assert.equal(same(row, { id: "one", harness: "fixture", harness_session_id: "upstream", cwd: "/work", ...change }), false);
  }
  for (const change of [{ image: { data: 1 } }, { pending: [{ text: "uncertain" }] }, { text: null }]) {
    assert.throws(() => decode({ ...state, conversations: [row, { ...row, id: "two", ...change }] }));
  }
  assert.throws(() => decode({ ...state, conversations: [row, row] }), /Duplicate/);
  assert.equal(decode({ ...state, conversations: [row, { ...row, cwd: "/changed" }] }).conversations.length, 2);
});

test("checkpoint writer serializes edits and captures the newest state after an in-flight save", async () => {
  const saved = [], status = [];
  let release, value = "first";
  const port = { async save(state, options) {
    saved.push({ state, options });
    if (saved.length === 1) await new Promise(resolve => { release = resolve; });
  } };
  const save = writer(port, () => ({ selected: "one", conversations: [{ ...row, text: value }] }),
    text => status.push(text));
  const first = save();
  value = "latest";
  const second = save();
  release();
  await Promise.all([first, second]);
  assert.deepEqual(saved.map(item => item.state.conversations[0].text), ["first", "latest"]);
  assert.ok(saved.every(item => item.options.dirty));
  assert.deepEqual(status, [""]);
});

test("checkpoint failure is visible and a later edit can retry without losing the draft", async () => {
  let fail = true;
  const status = [];
  const save = writer({ async save() { if (fail) throw Error("Storage full"); } },
    () => ({ selected: "one", conversations: [row] }), text => status.push(text));
  await assert.rejects(save(), /Storage full/);
  assert.match(status[0], /Keep this workspace open/);
  fail = false;
  await save();
  assert.equal(status.at(-1), "");
});

test("embedded checkpoints distinguish a known terminal from an unconfirmed start", async () => {
  const state = { selected: "", conversations: [], embedded: {
    id: "", harness: "fixture", created_at: "", cwd: "/work", pending: true,
  } };
  assert.equal(decode(state), state);
  assert.throws(() => decode({ ...state, embedded: { ...state.embedded, pending: false } }), /terminal/);
  const saved = [];
  const save = writer({ async save(state, options) { saved.push(options); } }, () => state, () => {});
  await save();
  assert.deepEqual(saved, [{ dirty: true }]);
  Object.assign(state.embedded, { id: "session", created_at: "2026-12-30T00:00:00Z", pending: false });
  assert.equal(decode(state), state);
  await save();
  assert.deepEqual(saved.at(-1), { dirty: false });
});
