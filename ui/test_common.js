/* Run with: node --test ui/test_common.js */
const assert = require("node:assert/strict");
const fs = require("node:fs");
const path = require("node:path");
const test = require("node:test");

global.window = {};
eval(fs.readFileSync(path.join(__dirname, "common.js"), "utf8"));
const H = global.window.Harness;

const registry = {
  landing: "opencode:web",
  harnesses: [
    {
      id: "opencode",
      label: "OpenCode",
      enabled: true,
      web: { mount: "opencode" },
      tui: { command: "opencode", args: [] },
    },
    {
      id: "claude",
      label: "Claude Code",
      enabled: true,
      web: null,
      tui: { command: "claude", args: [] },
    },
    {
      id: "hidden",
      label: "Hidden",
      enabled: false,
      web: { mount: "hidden" },
      tui: { command: "hidden" },
    },
    {
      id: "custom",
      label: "My agent",
      enabled: true,
      web: null,
      tui: { command: "/opt/my-agent", args: ["--tui"] },
    },
  ],
};

test("Orqella is always the first landing option", () => {
  const options = H.landingOptions(registry);
  assert.equal(options[0].value, "orqella");
  assert.equal(options[0].label, "Orqella Agent Harness");
});

test("landing options follow the enabled registry entries", () => {
  const values = H.landingOptions(registry).map((option) => option.value);
  assert.deepEqual(values, [
    "orqella",
    "opencode:web",
    "opencode:tui",
    "claude:tui",
    "custom:tui",
  ]);
});

test("landingTarget resolves web, tui, and Orqella", () => {
  assert.equal(H.landingTarget(registry, "opencode:web").kind, "web");
  assert.equal(H.landingTarget(registry, "claude:tui").kind, "tui");
  assert.equal(H.landingTarget(registry, "custom:tui").entry.id, "custom");
  assert.equal(H.landingTarget(registry, "orqella"), null);
  assert.equal(H.landingTarget(registry, "hidden:tui"), null);
  assert.equal(H.landingTarget(registry, "missing:web"), null);
  assert.equal(H.landingTarget(registry, "opencode:desktop"), null);
});

test("a plain page load is not an explicit workspace path", () => {
  assert.equal(H.isExplicitWorkspacePath(""), false);
  assert.equal(H.isExplicitWorkspacePath("?"), false);
});

test("deep links and Orqella hooks stay in the workspace", () => {
  for (const search of [
    "?session=ses_1",
    "?harness=opencode",
    "?cwd=%2Ftmp",
    "?stay=1",
    "?harness=opencode&session=ses_1&cwd=%2Ftmp",
  ]) {
    assert.equal(H.isExplicitWorkspacePath(search), true, search);
  }
});

test("embedded terminal websocket paths stay on the current node", () => {
  global.location = { pathname: "/n/eoluSERV/m/agent-harness/", origin: "http://localhost", protocol: "http:" };
  assert.equal(
    H.embeddedWsPath({ module: { id: "agent-harness" } }, "abc"),
    "/n/eoluSERV/m/agent-harness/ws/embedded/abc",
  );
  global.location = { pathname: "/m/agent-harness/", origin: "http://localhost", protocol: "http:" };
  assert.equal(
    H.embeddedWsPath({ module: { id: "agent-harness" } }, "abc"),
    "/m/agent-harness/ws/embedded/abc",
  );
});
