// Use a checksum-verified Shell Kit distribution and a disposable hub.
import assert from "node:assert/strict";
import { execFileSync } from "node:child_process";
import { once } from "node:events";
import { mkdir, readFile, writeFile } from "node:fs/promises";
import { createServer } from "node:http";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";

const kit = process.env.ORQELLA_SHELL_KIT;
const official = process.env.ORQELLA_OFFICIAL_PACKAGE;
test("Web startup: a rejected pairing requires a fresh launcher, Back never pairs again", {
  skip: !(kit && official), timeout: 90000,
}, async t => {
  const { machine, installProducts } = await import(join(kit, "conformance/fleet.mjs"));
  const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
  // Only the upstream service is simulated. Run the actual module and both
  // packaged products with a disposable host home and no host credentials.
  let pairs = 0;
  const requests = [];
  const service = createServer((req, res) => {
    if (req.url === "/api/info") return res.end("{}");
    if (req.url === "/api/pair" && req.method === "POST") {
      return res.end(JSON.stringify({ code: `fixture-${++pairs}` }));
    }
    requests.push(req.url);
    if (req.url.startsWith("/auth/connect/")) {
      if (pairs % 2) return res.writeHead(403).end("Expired");
      return res.writeHead(303, {
        "Set-Cookie": "fixture=yes; HttpOnly; SameSite=None; Secure; Partitioned; Path=/",
        Location: "/paired",
      }).end();
    }
    res.writeHead(200, { "Content-Type": "text/html" });
    res.end(req.headers.cookie === "fixture=yes" ? "<p>Fixture workspace</p>" : "<p>Signed out</p>");
  });
  service.listen(0, "127.0.0.1");
  await once(service, "listening");
  t.after(() => service.close());
  const apps = service.address().port;
  const hub = await machine(t, { apps, disposableUser: true });
  const config = join(hub.home, "user/.config/opencode");
  await mkdir(config, { recursive: true });
  await writeFile(join(config, "service.json"), JSON.stringify({ port: apps, password: "fixture" }));
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  t.after(() => browser.close());
  const admin = await browser.newPage();
  await installProducts(hub, admin);
  const headers = { "X-Orqella": "1" };
  const api = hub.origin + "/api/v1";
  const installed = await admin.request.post(api + "/modules/install", {
    headers, data: { path: fileURLToPath(new URL("../", import.meta.url)) },
  });
  assert.equal(installed.status(), 200);
  const data = join(hub.home, "data/modules/agent-harness/data");
  await mkdir(data, { recursive: true });
  await writeFile(join(data, "harnesses.json"), JSON.stringify({
    version: 1, default: "fixture", landing: "fixture:web", harnesses: [
      { id: "fixture", command: "missing-fixture", label: "Fixture",
        web: { mount: "demo", url: `http://127.0.0.1:${apps}`, handoff: "opencode" } },
    ],
  }));
  const inventory = await (await admin.request.get(api + "/nodes/local/modules")).json();
  const { permission_revision } = inventory.find(item => item.id === "agent-harness");
  const grant = await admin.request.post(api + "/nodes/local/modules/agent-harness/permissions/reviewed", {
    headers, data: { permission_revision, permissions: ["backend", "storage", "app.open"], sandbox_acknowledged: true },
  });
  assert.equal(grant.status(), 200);
  assert.ok(!(await grant.json()).sidecar_error);
  for (const atlas of [false, true]) {
    const page = await browser.newPage();
    page.setDefaultTimeout(12000);
    const before = pairs;
    requests.length = 0;
    await hub.unlock(page, "/__orqella/recovery?module=agent-harness");
    await page.locator("article", { hasText: atlas ? "io.orqella.examples.atlas" : "io.orqella.shell" })
      .getByText("Use on this client").click();
    const retry = page.getByRole("button", { name: "Retry", exact: true });
    await retry.waitFor();
    assert.deepEqual(requests, [`/auth/connect/fixture-${before + 1}`]);
    await retry.click();
    await page.frameLocator(atlas ? "article.expanded iframe" : "#appFrame").getByText("Fixture workspace").waitFor();
    assert.deepEqual(requests, [`/auth/connect/fixture-${before + 1}`, `/auth/connect/fixture-${before + 2}`, "/paired", "/"]);
    await page.goBack();
    await page.getByRole("button", { name: "Reopen module" }).waitFor();
    assert.equal(pairs, before + 2);
    assert.equal(await page.evaluate(() => /fixture-|auth_token|__orqella_access/.test(
      JSON.stringify([history.state, localStorage, sessionStorage]))), false);
    await page.close();
  }
});

test("one settings editor across Atlas, Agents and module details", {
  skip: !(kit && official) && "requires ORQELLA_SHELL_KIT and ORQELLA_OFFICIAL_PACKAGE",
  timeout: 90000,
}, async t => {
  const { machine, daemon } = await import(join(kit, "conformance/fleet.mjs"));
  const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");
  const hub = await machine(t);
  const build = join(hub.home, "atlas");
  execFileSync("sh", ["build.sh", kit, build], { cwd: join(kit, "examples/atlas"),
    env: { PATH: process.env.PATH, ORQELLA_HOME: hub.home, ORQELLA: daemon } });
  const browser = await chromium.launch({ executablePath: process.env.CHROMIUM_PATH });
  t.after(() => browser.close());
  const page = await browser.newPage();
  page.setDefaultTimeout(12000);
  const errors = [];
  page.on("pageerror", error => errors.push(error.message));
  const recovery = "/__orqella/recovery";
  await hub.unlock(page, recovery);
  await page.locator("#install summary").first().click();
  const response = await page.request.post(hub.origin + "/api/v1/modules/install", {
    headers: { "X-Orqella": "1" }, data: { path: fileURLToPath(new URL("../", import.meta.url)) },
  });
  assert.equal(response.status(), 200);
  const data = join(hub.home, "data/modules/agent-harness/data");
  await mkdir(data, { recursive: true });
  // No managed service, real agent, credentials or provider connection.
  const file = join(data, "harnesses.json");
  const saved = async () => JSON.parse(await readFile(file, "utf8"));
  await writeFile(file, JSON.stringify({ version: 1, default: "fixture", harnesses: [
    { id: "opencode", transport: "acp", command: "missing-test-adapter", enabled: false },
    { id: "fixture", command: "missing-fixture", label: "Fixture", args: ["", "a b"],
      env: { TEST: "  blank  " }, tui: { command: "fixture-tui" } },
  ] }));
  for (const [archive, id] of [[official, "io.orqella.shell"],
    [join(build, "dist/orqella-shell-0.1.0.tar.gz"), "io.orqella.examples.atlas"]]) {
    await page.locator('#install input[type="file"]').setInputFiles(archive);
    await page.getByText("Approve and install").waitFor();
    const report = page.getByLabel(/I reviewed this unsigned report/);
    if (await report.count()) await report.check();
    page.once("dialog", dialog => dialog.accept());
    await page.getByText("Approve and install").click();
    await page.locator("#products article", { hasText: id }).waitFor();
  }
  const use = id => page.locator("#products article", { hasText: id }).getByText("Use on this client").click();
  const button = name => page.getByRole("button", { name, exact: true });
  const module = page.locator("main article", { hasText: "Agent Harness" });
  await use("io.orqella.examples.atlas");
  await button("Modules").click();
  await module.getByText("Manage", { exact: true }).click();
  await page.locator("input[value=backend]").check();
  page.once("dialog", dialog => dialog.accept());
  await button("Save permissions").click();
  await module.getByText("settings", { exact: true }).click({ timeout: 45000 });
  const frame = page.frameLocator("main iframe");
  await frame.getByText("Settings loaded.").waitFor();
  assert.equal(await frame.locator("#defaultAgent").inputValue(), "fixture");
  assert.match(await frame.locator("#defaultHint").textContent(), /unavailable/);
  assert.equal(await frame.locator("#defaultAgent option[value=opencode]").count(), 0);
  await frame.locator("#defaultAgent").selectOption("codex");
  await frame.locator("#landing").selectOption("fixture:tui");
  assert.equal((await saved()).default, "fixture");
  await frame.locator("#save").click();
  await frame.getByText("Settings saved.").waitFor();
  const prior = await saved();
  assert.equal(prior.default, "codex");
  assert.equal(prior.landing, "fixture:tui");
  const fixture = prior.harnesses.find(item => item.id === "fixture");
  assert.deepEqual(fixture.args, ["", "a b"]);
  assert.equal(fixture.env.TEST, "  blank  ");
  const agent = async () => (await (await page.request.get(hub.origin + "/api/v1/info")).json()).config.agent;
  const buildAgent = await agent();
  await page.goto(hub.origin + recovery);
  await use("io.orqella.shell");
  await page.click("[data-view=settings]");
  await page.click("[data-settings-tab=agents]");
  const editor = page.frameLocator("[data-settings-frame=agent-harness]");
  await editor.getByText("Settings loaded.").waitFor();
  assert.equal(await editor.locator("#defaultAgent").inputValue(), "codex");
  assert.equal(await editor.locator("#landing").inputValue(), "fixture:tui");
  await editor.locator("[data-probe=fixture]").press("Enter");
  await editor.getByText("Probed fixture.").waitFor();
  await editor.locator("#defaultAgent").selectOption("fixture");
  await editor.locator("#landing").selectOption("orqella");
  // Probing and changing the landing hint resize this embedded editor.
  // Exercise keyboard activation while its parent adjusts the scroll area.
  await editor.locator("#save").press("Enter");
  await editor.getByText("Settings saved.").waitFor();
  await page.click("[data-open-module-details]");
  await editor.getByText("Settings loaded.").waitFor();
  assert.equal(await editor.locator("#defaultAgent").inputValue(), "fixture");
  assert.equal(await editor.locator("#landing").inputValue(), "orqella");
  assert.deepEqual((await saved()).harnesses, prior.harnesses);
  assert.deepEqual(await agent(), buildAgent);
  assert.deepEqual(errors, []);
});
