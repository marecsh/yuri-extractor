/* Starts the real server on the demo archive and clicks through the real page in jsdom.
 * Needs `npm install jsdom`; skipped without it. jsdom does not lay pages out, so looks,
 * scrolling and media playback are not covered.
 */
"use strict";
const test = require("node:test");
const assert = require("node:assert");
const { spawn, execFileSync } = require("node:child_process");
const fs = require("node:fs");
const os = require("node:os");
const path = require("node:path");

let jsdom = null;
try { jsdom = require("jsdom"); } catch (e) { /* optional */ }

const root = path.resolve(__dirname, "../..");
const python = process.env.PYTHON || (process.platform === "win32" ? "python" : "python3");

async function until(check, what) {
  for (let i = 0; i < 200; i++) {
    const value = check();
    if (value) return value;
    await new Promise((resolve) => setTimeout(resolve, 25));
  }
  throw new Error("timed out waiting for " + what);
}

test("the viewer page", { skip: !jsdom && "jsdom is not installed", timeout: 60000 }, async (t) => {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), "viewer-"));
  const db = path.join(dir, "9000.db");
  execFileSync(python, [path.join(root, "tests/demo_archive.py"), db]);
  const port = 20000 + Math.floor(Math.random() * 20000);
  const server = spawn(python, [path.join(root, "src/view_archive.py"), db, "--port", String(port)]);
  let log = "";
  server.stderr.on("data", (d) => { log += d; });
  let dom;
  t.after(async () => {
    if (dom) dom.window.close();
    if (server.exitCode === null) {
      const gone = new Promise((resolve) => server.once("exit", resolve));
      server.kill();
      await gone;
    }
    fs.rmSync(dir, { recursive: true, force: true });
  });
  await until(() => log.includes("Serving"), "the server");

  const base = `http://127.0.0.1:${port}/`;
  const errors = [];
  const console_ = new jsdom.VirtualConsole();
  console_.on("jsdomError", (e) => { if (!/Could not load (img|video|audio)/.test(e.message)) errors.push(e.message); });
  console_.on("error", (e) => errors.push(String(e)));
  dom = await jsdom.JSDOM.fromURL(base, {
    runScripts: "dangerously", resources: "usable", pretendToBeVisual: true, virtualConsole: console_,
    beforeParse(window) {
      window.fetch = (url, options) => fetch(new URL(url, base), options);
      window.HTMLElement.prototype.scrollIntoView = () => {};
    },
  });
  const { window } = dom;
  const { document } = window;
  const $ = (s) => document.querySelector(s);
  const $$ = (s) => [...document.querySelectorAll(s)];
  const click = (el) => el.dispatchEvent(new window.MouseEvent("click", { bubbles: true }));
  const channel = (name) => $$(".channel").find((c) => c.querySelector(".name").textContent === name);
  const search = async (text) => {
    $("#side-panel").replaceChildren();
    $("#search-input").value = text;
    $("#search-form").dispatchEvent(new window.Event("submit", { cancelable: true }));
    await until(() => $("#side-panel .panel-msg, #side-panel .empty"), "results for " + text);
  };

  await until(() => $$(".msg").length, "the first messages");

  await t.test("shows the channel list", () => {
    for (const name of ["general", "announcements", "staff", "help", "side quest"]) assert.ok(channel(name), name);
  });

  await t.test("switches channel", async () => {
    click(channel("announcements"));
    await until(() => $("#messages").textContent.includes("announcement"), "announcements");
  });

  await t.test("opens a forum post", async () => {
    click(channel("help"));
    click(await until(() => $(".post"), "the post list"));
    await until(() => $("#messages").textContent.includes("I cannot log in"), "the post");
  });

  await t.test("shows the start of a channel with replies, mentions and embeds", async () => {
    window.location.hash = "#/channel/10";
    await until(() => $("#channel-title").textContent.includes("general"), "general");
    const date = $("#jump-date");
    date.value = "2026-01-01";
    date.dispatchEvent(new window.Event("change"));
    await until(() => $(".system") && $(".reply:not(.missing)"), "the first day");
    assert.ok($(".mention").textContent.startsWith("@"));
    assert.ok($(".reaction"));
    assert.ok($(".embed .e-title").textContent.includes("v1.2.0"));
  });

  await t.test("reveals a spoiler", async () => {
    const spoiler = await until(() => $(".spoiler"), "a spoiler");
    click(spoiler);
    assert.ok(spoiler.classList.contains("revealed"));
  });

  await t.test("lists pins and members", async () => {
    click($("#btn-pins"));
    await until(() => $("#side-panel .panel-msg"), "pins");
    click($("#btn-members"));
    await until(() => $$("#side-panel .member").length === 3, "members");
  });

  await t.test("shows the media gallery", async () => {
    click($("#btn-gallery"));
    await until(() => $$("#side-panel .tile").length === 2, "tiles");
  });

  await t.test("searches, then hides the results on an outside click", async () => {
    await search("from:bob has:pinned");
    assert.ok($("#side-panel").textContent.includes("Rules"));
    click($("#composer"));
    assert.ok($("#side-panel").hidden);
  });

  await t.test("suggests filters and values", async () => {
    const input = $("#search-input");
    input.value = "";
    input.focus();
    await until(() => $$(".ac-item").length === 7, "filter list");
    input.value = "from:al";
    input.setSelectionRange(7, 7);
    input.dispatchEvent(new window.Event("input"));
    click(await until(() => $$(".ac-item").find((i) => i.textContent.startsWith("Alice")), "Alice"));
    assert.strictEqual(input.value, "from:Alice ");
  });

  await t.test("toggles the theme", () => {
    const before = document.documentElement.dataset.theme;
    click($("#btn-theme"));
    assert.notStrictEqual(document.documentElement.dataset.theme, before);
  });

  await t.test("has no script errors", () => assert.deepStrictEqual(errors, []));
});
