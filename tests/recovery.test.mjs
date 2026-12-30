import assert from "node:assert/strict";
import { mkdir, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { fileURLToPath } from "node:url";
import { test } from "node:test";

const kit = process.env.ORQELLA_SHELL_KIT;
test("workspace restores selected conversation and unsent drafts without replaying uncertain delivery", {
  skip: !kit && "requires ORQELLA_SHELL_KIT", timeout: 90000,
}, async t => {
  const { machine } = await import(join(kit, "conformance/fleet.mjs"));
  const { destinationPath } = await import(join(kit, "destinations.js"));
  const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
  const hub = await machine(t, { machineId: "desk" });
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(15000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  await hub.unlock(page, "/__orqella/recovery");
  const headers = { "X-Orqella": "1" };
  const api = hub.origin + "/api/v1";
  const installed = await page.request.post(api + "/modules/install", {
    headers, data: { path: fileURLToPath(new URL("../", import.meta.url)) },
  });
  assert.equal(installed.status(), 200);
  const root = join(hub.home, "data/modules/agent-harness");
  const data = join(root, "data"), workspace = join(hub.home, "workspace");
  await mkdir(data, { recursive: true }); await mkdir(workspace);
  await writeFile(join(data, "harnesses.json"), JSON.stringify({
    version: 1, default: "fixture", landing: "orqella", harnesses: [
      { id: "opencode", enabled: false },
      { id: "fixture", kind: "acp", label: "Fixture", command: "python3",
        args: [join(root, "backend/tests/mock_acp_agent.py")], enabled: true },
    ],
  }));
  const inventory = await (await page.request.get(api + "/nodes/local/modules")).json();
  const module = inventory.find(item => item.id === "agent-harness");
  const grant = await page.request.post(api + "/nodes/local/modules/agent-harness/permissions/reviewed", {
    headers, data: { permission_revision: module.permission_revision, permissions: ["backend", "storage"], sandbox_acknowledged: true },
  });
  assert.equal(grant.status(), 200);
  assert.ok(!(await grant.json()).sidecar_error);
  const rpc = async (path, body, method = "POST") => {
    const response = await page.request.post(api + "/modules/agent-harness/rpc", {
      headers, data: { method: "backend.request", params: { path, method, body } },
    });
    const result = await response.json();
    assert.equal(result.ok, true, JSON.stringify(result));
    return result.result;
  };
  const first = await rpc("/api/sessions", { harness: "fixture", cwd: workspace, title: "First" });
  const second = await rpc("/api/sessions", { harness: "fixture", cwd: workspace, title: "Second" });
  assert.ok(first.id && second.id);
  await page.goto(hub.origin + destinationPath({
    version: 1, hub: "desk", kind: "module", node: "local", machine: "desk", module: "agent-harness",
  }));
  const frame = page.frameLocator("main > iframe");
  const choose = async session => {
    await frame.locator("#search").fill(session.id);
    await frame.locator(`[data-session="${session.id}"]`).click();
    await frame.locator(`[data-session="${session.id}"].active`).waitFor();
    await frame.locator("#search").fill("");
  };
  await frame.locator("#prompt:not(:disabled)").waitFor();
  await choose(first);
  await frame.locator("#prompt:not(:disabled)").waitFor();
  await frame.locator("#prompt").fill("First unsent");
  await choose(second);
  await frame.locator("#prompt:not(:disabled)").waitFor();
  await frame.locator("#prompt").fill("Second unsent");
  const saved = async text => page.waitForFunction(async text => {
    const { openRecoveryStore } = await import("/__orqella/view-assets/recovery-store.js");
    const store = openRecoveryStore();
    try { return (await store.list()).some(row => row.state.conversations?.some(item => item.text === text)); }
    finally { await store.close(); }
  }, text);
  await saved("Second unsent");
  page.on("dialog", dialog => dialog.accept());
  await page.reload();
  await frame.locator("#prompt:not(:disabled)").waitFor();
  assert.equal(await frame.locator("#prompt").inputValue(), "Second unsent");
  await choose(first);
  assert.equal(await frame.locator("#prompt").inputValue(), "First unsent");
  await frame.locator("#prompt:not(:disabled)").waitFor();
  let submissions = 0;
  await page.route("**/agent-harness/rpc", async route => {
    const { method, params } = route.request().postDataJSON();
    if (method !== "backend.request" || !params.path.endsWith("/prompt")) return route.continue();
    submissions++;
    // An unavailable reply is deliberately not proof of delivery or rejection.
    return route.abort();
  });
  await frame.locator("#send").click();
  try { await frame.getByText(/Check this conversation on/).waitFor({ timeout: 35000 }); }
  catch (error) {
    throw new Error(`${error.message}\nSubmissions: ${submissions}; errors: ${JSON.stringify(errors)}\n${await frame.locator("body").innerText()}`);
  }
  assert.equal(submissions, 1);
  await page.reload();
  await frame.getByText(/Delivery is uncertain\. Check this conversation before resending\./).waitFor();
  assert.equal(submissions, 1);
  await rpc(`/api/sessions/${second.id}`, undefined, "DELETE");
  await page.reload();
  try { await frame.locator("#retainedDrafts summary").click(); }
  catch (error) {
    const saved = await page.evaluate(async () => {
      const { openRecoveryStore } = await import("/__orqella/view-assets/recovery-store.js");
      const store = openRecoveryStore();
      try { return { history: history.state, rows: await store.list() }; }
      finally { await store.close(); }
    });
    throw new Error(`${error.message}\n${JSON.stringify(saved)}\n${await frame.locator("body").innerText()}`);
  }
  assert.match(await frame.getByLabel(`Recovered draft ${second.id}`).inputValue(), /Second unsent/);
  assert.equal(submissions, 1);
  assert.deepEqual(errors, []);
});
