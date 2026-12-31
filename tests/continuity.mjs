import assert from "node:assert/strict";
import test from "node:test";
import { fileURLToPath } from "node:url";
const { chromium } = await import(process.env.PLAYWRIGHT_MODULE || "playwright");

async function fixture(t, kind) {
  const browser = await chromium.launch({executablePath:process.env.CHROMIUM_PATH});
  t.after(() => browser.close());
  const page = await browser.newPage({viewport:{width:390,height:720}});
  const errors = [];
  page.on("pageerror", e => errors.push(e.message));
  t.after(() => assert.deepEqual(errors, []));
  page.setDefaultTimeout(5000);
  await page.route("**/*", r => {
    const {origin,pathname} = new URL(r.request().url());
    if (origin !== "https://workspace.test" || !/^\/[\w./-]+\.(js|css|html)$/.test(pathname) || pathname.startsWith("/assets/"))
      return r.abort();
    return r.fulfill({path:fileURLToPath(new URL("../ui" + pathname, import.meta.url))});
  });
  await page.addInitScript(kind => {
    const entry = {id:"opencode",label:"OpenCode",web:{mount:"demo",handoff:"opencode"}};
    const session = {id:"one",harness:entry.id,cwd:"/project",created_at:"fixture",title:"Test",status:"idle"};
    const ctx = {node:{name:"Studio"},client:"mobile",module:{id:"agent-harness",granted_permissions:["backend","app.open"]}};
    if (kind === "tui-storage-failure") ctx.view_state = 1;
    window.writes = [];
    window.channels = [];
    window.WebSocket = class {
      static OPEN = 1;
      constructor() { this.readyState = 1; channels.push(this); }
      close() { this.readyState = 3; }
      send(data) { writes.push(JSON.parse(data).type); }
    };
    window.readyChannel = (id = "one",items = []) => channels.at(-1).onmessage({data:JSON.stringify({
      type:"ready", session:{...session,id,status:kind === "tui" ? "running" : "idle",queue:{revision:1,items}},
    })});
    window.orqella = {
      ready(fn) { fn(ctx); },
      async viewState() { throw Error("Fixture storage unavailable"); },
      onContext(fn) { window.update = changes => fn({...ctx,...changes}); },
      async call(method,{path,method:verb,body} = {}) {
        if (method === "app.open") writes.push(method);
        if (method !== "backend.request") return null;
        if (verb === "POST") writes.push(path);
        if (path === "/api/startup") return {kind:kind.startsWith("tui") ? "tui" : kind,harness:entry};
        if (path === "/api/registry" || path === "/api/harnesses") return {harnesses:[entry]};
        if (path.startsWith("/api/sessions?")) return {sessions:[session]};
        if (path.endsWith("/prompt")) {
          window.accepted = {id:body.client_id,text:body.text,images:[]};
          throw Error("Lost response");
        }
        if (path.startsWith("/api/native/status")) return {available:true,running:true};
        if (path === "/api/native/pair") return new Promise(resolve => {
          window.finish = () => resolve({handoff:"/fixture"});
        });
        if (path === "/api/embedded/start") return {session:{...session,status:"running"}};
        return {};
      },
    };
  },kind);
  await page.goto("https://workspace.test/index.html" + (kind === "orqella" ? "?session=one" : ""));
  return page;
}

test("interrupted prompt: retain the next draft, reconcile by ID, end on revocation", async t => {
  const page = await fixture(t,"orqella");
  await page.waitForFunction(() => channels.length === 1);
  assert.ok(await page.isDisabled("#send"));
  await page.evaluate(() => readyChannel());
  await page.locator("#iconHelp").getByText(/Refresh icon login/).waitFor();
  await page.fill("#prompt","one request");
  await page.click("#send");
  await page.getByText(/Delivery unconfirmed.*Studio/).waitFor();
  await page.fill("#prompt","private draft");
  await page.evaluate(() => update({paused:true}));
  assert.ok(await page.isDisabled("#send"));
  await page.evaluate(() => update({paused:false}));
  assert.ok(await page.isDisabled("#send"));
  await page.evaluate(() => readyChannel("one",[accepted]));
  assert.equal(await page.inputValue("#prompt"),"private draft");
  assert.equal(await page.getByText(/Delivery unconfirmed/).count(),0);
  assert.match(await page.innerText("#queued"), /one request/);
  await page.evaluate(() => {update({paused:true});update({paused:false});readyChannel("other");});
  assert.ok(await page.isDisabled("#send"));
  await page.evaluate(() => {update({module:{granted_permissions:[]}});update({});});
  await page.getByText(/access ended on Studio/).waitFor();
  assert.ok(!await page.isVisible("#prompt"));
  assert.deepEqual(await page.evaluate(() => writes),["/api/sessions/one/prompt"]);
});

test("an interrupted pairing cannot open a late handoff", async t => {
  const page = await fixture(t,"web");
  await page.waitForFunction(() => !!window.finish);
  await page.evaluate(() => {update({paused:true});update({paused:false});finish();});
  await page.getByText(/fresh login/).waitFor();
  assert.deepEqual(await page.evaluate(() => writes),["/api/native/pair"]);
});

test("embedded terminal input requires the intended running session after each pause", async t => {
  const page = await fixture(t,"tui");
  await page.waitForFunction(() => channels.length === 1);
  const key = page.locator("[data-embed-key=esc]");
  await key.click();
  await page.evaluate(() => readyChannel());
  await key.click();
  await page.evaluate(() => {update({paused:true});update({paused:false});});
  await key.click();
  await page.evaluate(() => readyChannel("other"));
  await key.click();
  assert.deepEqual(await page.evaluate(() => writes),["/api/embedded/start","resize","input"]);
});

test("unavailable recovery storage cannot automatically start another embedded TUI", async t => {
  const page = await fixture(t, "tui-storage-failure");
  await page.getByText("Saved TUI could not be checked", { exact: true }).waitFor();
  assert.deepEqual(await page.evaluate(() => writes), []);
  await page.getByRole("button", { name: "Start TUI", exact: true }).click();
  await page.waitForFunction(() => channels.length === 1);
  assert.deepEqual(await page.evaluate(() => writes), ["/api/embedded/start"]);
});
