import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import test from "node:test";

const kit = process.env.ORQELLA_SHELL_KIT;
test("embedded TUI reattaches after renderer loss and never replaces an ended session during recovery", {
  skip: !kit && "requires ORQELLA_SHELL_KIT", timeout: 90000,
}, async t => {
  const { machine } = await import(join(kit, "conformance/fleet.mjs"));
  const { destinationPath } = await import(join(kit, "destinations.js"));
  const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
  const hub = await machine(t, { machineId: "desk" });
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  t.after(() => browser.close());
  const context = await browser.newContext();
  let page = await context.newPage();
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await hub.unlock(page, "/__orqella/recovery");
  await page.waitForFunction(async () => (await (await fetch("/__orqella/session")).json()).privileged);
  const headers = { "X-Orqella": "1" }, api = hub.origin + "/api/v1";
  const installed = await page.request.post(api + "/modules/install", {
    headers, data: { path: fileURLToPath(new URL("../", import.meta.url)) },
  });
  assert.equal(installed.status(), 200);
  const root = join(hub.home, "data/modules/agent-harness");
  const data = join(root, "data");
  await mkdir(data, { recursive: true });
  await writeFile(join(data, "harnesses.json"), JSON.stringify({
    version: 1, default: "fixture", landing: "fixture:tui", harnesses: [
      { id: "opencode", enabled: false },
      { id: "fixture", kind: "acp", label: "Fixture", command: "python3", enabled: true,
        args: [join(root, "backend/tests/mock_acp_agent.py")],
        tui: { command: "python3", args: ["-u", "-c",
          "import sys\nprint('fixture-ready', flush=True)\nfor line in sys.stdin: print('received:'+line.strip(), flush=True)"] } },
    ],
  }));
  const inventory = await (await page.request.get(api + "/nodes/local/modules")).json();
  const module = inventory.find(item => item.id === "agent-harness");
  const grant = await page.request.post(api + "/nodes/local/modules/agent-harness/permissions/reviewed", {
    headers, data: { permission_revision: module.permission_revision,
      permissions: ["backend", "storage"], sandbox_acknowledged: true },
  });
  assert.equal(grant.status(), 200);
  assert.ok(!(await grant.json()).sidecar_error);
  const rpc = async (path, method = "GET", body) => {
    const response = await page.request.post(api + "/modules/agent-harness/rpc", {
      headers, data: { method: "backend.request", params: { path, method, ...(body === undefined ? {} : { body }) } },
    });
    const value = await response.json();
    assert.equal(value.ok, true, JSON.stringify(value));
    return value.result;
  };
  let starts = 0, loseStart = false;
  await context.route("**/agent-harness/rpc", async route => {
    const request = route.request().postDataJSON();
    if (request?.params?.path === "/api/embedded/start") {
      starts++;
      if (loseStart) {
        await route.fetch(); // Create exactly once, then lose only its reply.
        return route.abort();
      }
    }
    return route.continue();
  });
  const destination = hub.origin + destinationPath({
    version: 1, hub: "desk", kind: "module", node: "local", machine: "desk", module: "agent-harness",
  });
  await page.goto(destination);
  let frame = page.frameLocator("main > iframe");
  await frame.locator("#startupChip", { hasText: /^running$/ }).waitFor();
  const original = (await rpc("/api/embedded")).sessions[0];
  assert.ok(original.id);
  await frame.locator(".xterm-helper-textarea").press("A");
  await frame.locator(".xterm-helper-textarea").press("Enter");
  await frame.locator(".xterm-rows", { hasText: "received:A" }).waitFor();
  await page.waitForFunction(async () => {
    const { openRecoveryStore } = await import("/__orqella/view-assets/recovery-store.js");
    const store = openRecoveryStore();
    try { return (await store.list()).some(row => row.state.embedded?.id && !row.state.embedded.pending); }
    finally { await store.close(); }
  });
  const history = await page.evaluate(() => window.history.state);
  const protocol = await page.context().newCDPSession(page);
  const crashed = new Promise(resolve => page.once("crash", resolve));
  void protocol.send("Page.crash").catch(() => {});
  await crashed;
  await page.close();
  page = await context.newPage();
  page.setDefaultTimeout(12000);
  page.on("pageerror", error => errors.push(error.message));
  // Model the browser restoring the tab's opaque history onto a fresh renderer.
  // No module state or input is injected; the real host validates its database.
  await page.addInitScript(history => {
    if (window === window.top && !sessionStorage.recoveryFixtureApplied) {
      window.history.replaceState(history, "");
      sessionStorage.recoveryFixtureApplied = "yes";
    }
  }, history);
  await page.goto(destination);
  frame = page.frameLocator("main > iframe");
  await frame.locator("#startupChip", { hasText: /^running$/ }).waitFor();
  await frame.locator(".xterm-rows", { hasText: "received:A" }).waitFor();
  assert.equal(starts, 1);
  assert.equal((await rpc("/api/embedded")).sessions[0].id, original.id);
  assert.equal((await frame.locator(".xterm-rows").innerText()).split("received:A").length - 1, 1);
  await rpc("/api/embedded/close", "POST", { harness: "fixture" });
  await page.reload();
  await frame.getByText("Saved Fixture TUI unavailable", { exact: true }).waitFor();
  assert.equal(starts, 1);
  assert.deepEqual((await rpc("/api/embedded")).sessions, []);
  await frame.getByRole("button", { name: "Restart TUI", exact: true }).click();
  await frame.locator("#startupChip", { hasText: /^running$/ }).waitFor();
  assert.equal(starts, 2);
  assert.notEqual((await rpc("/api/embedded")).sessions[0].id, original.id);
  loseStart = true;
  await frame.locator("#startupRestart").click();
  await frame.getByText("Could not start Fixture TUI", { exact: true }).waitFor({ timeout: 35000 });
  const unconfirmed = (await rpc("/api/embedded")).sessions[0];
  assert.equal(unconfirmed.status, "running");
  await page.reload();
  await frame.getByText("Saved Fixture TUI unavailable", { exact: true }).waitFor();
  assert.equal(starts, 3);
  assert.equal((await rpc("/api/embedded")).sessions[0].id, unconfirmed.id);
  assert.deepEqual(errors, []);
});
