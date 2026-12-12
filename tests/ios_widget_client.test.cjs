const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../integrations/ios_widget/ParaGraph.js"), "utf8");
const accountKey = "paragraph-ios-widget-v1";
const endpoint = "https://script.google.com/macros/s/AKfycbx_fixture_testing_only/exec";
const device = "a".repeat(32);
const token = "b".repeat(64);

function snapshot() {
  const layout = {
    version: 2, group: "ПД26-4", day: "Пт, 11 декабря", status: "Перерыв", more: 0,
    rows: [
      {number: 2, time: "09:40–11:10", subject: "История", detail: "ауд. 305 · ТЕСТ", chip: "Далее", mood: "next"},
      {number: 3, time: "11:50–13:20", subject: "Математика", detail: "ауд. 109Б · ЭИОС", chip: "", mood: ""},
    ],
  };
  const comment = Buffer.from("ParaGraph:" + JSON.stringify(layout));
  const marker = Buffer.from([255, 216, 255, 254, (comment.length + 2) >> 8, (comment.length + 2) & 255]);
  return {
    ok: true, day: "2026-12-11", revision: "c".repeat(64),
    image: Buffer.concat([marker, comment, Buffer.from([255, 217])]).toString("base64"),
    refresh: Math.floor(Date.now()/1000) + 600, until: Math.floor(Date.now()/1000) + 1800,
  };
}

async function runWidget({inWidget = true, parameter = "", family = "medium", cache = new Map(), respond}) {
  const keychain = new Map([[accountKey, JSON.stringify({endpoint, device, token})]]);
  const calls = [];
  const widgets = [];
  const text = [];
  const images = [];
  const fileStore = {
    joinPath: (dir, filename) => dir + "/" + filename, documentsDirectory: () => "/cache",
    fileExists: key => cache.has(key), readString: key => cache.get(key), writeString: (key, value) => cache.set(key, value),
    remove: key => cache.delete(key),
  };
  class Stack {
    addText(value) { text.push(value); return {centerAlignText() {}}; }
    addSpacer() {}
    addStack() { return new Stack(); }
    layoutHorizontally() {}
    layoutVertically() {}
    centerAlignContent() {}
    setPadding() {}
  }
  class Widget extends Stack {
    addImage(image) {
      images.push(image);
      return {applyFillingContentMode() {}, centerAlignImage() {}};
    }
    presentLarge() { widgets.push(this); }
  }
  class Request {
    async loadJSON() {
      const body = JSON.parse(this.body);
      calls.push(body);
      return respond(body);
    }
  }
  const context = {
    args: {queryParameters: {}, widgetParameter: parameter},
    config: {runsInWidget: inWidget, widgetFamily: family},
    FileManager: {local: () => fileStore},
    Keychain: {contains: key => keychain.has(key), get: key => keychain.get(key), remove: key => keychain.delete(key)},
    Request,
    ListWidget: Widget,
    Color: class {static white() { return "white"; }},
    Font: {boldSystemFont: size => size, systemFont: size => size},
    Data: {
      fromBytes: bytes => ({toRawString: () => Buffer.from(bytes).toString("utf8")}),
      fromBase64String: value => ({getBytes: () => [...Buffer.from(value, "base64")]}),
    },
    Image: {fromData: () => ({})},
    Script: {setWidget: widget => widgets.push(widget), complete() {}},
  };
  await vm.runInNewContext(`(async () => { ${source} })()`, context);
  return {calls, widgets, text, images, keychain};
}

test("the medium widget presents actual text without relying on a background image", async () => {
  const result = await runWidget({respond: snapshot});
  assert.equal(result.widgets.length, 1);
  assert.equal(result.widgets[0].backgroundImage, undefined);
  assert.deepEqual(result.images, []);
  assert.ok(result.text.includes("История"));
  assert.ok(result.text.includes("Математика"));
  assert.ok(result.text.some(value => value.includes("09:40") && value.includes("305")));
});

test("the artwork option adds the original image as widget content", async () => {
  const result = await runWidget({parameter: "карточка", respond: snapshot});
  assert.equal(result.widgets.length, 1);
  assert.equal(result.widgets[0].backgroundImage, undefined);
  assert.equal(result.images.length, 1);
});

test("opening Scriptable preloads each size and keeps a cached card during a temporary outage", async () => {
  const cache = new Map();
  const app = await runWidget({inWidget: false, family: null, cache, respond: snapshot});
  assert.deepEqual(app.calls.map(call => call.family), ["small", "medium", "large"]);
  const cached = await runWidget({cache, respond: () => { throw new Error("offline"); }});
  assert.ok(cached.text.includes("История"));
  const revoked = await runWidget({cache, respond: () => ({ok: false, error: "denied"})});
  assert.equal(revoked.keychain.has(accountKey), false);
  assert.equal(cache.size, 0);
  assert.ok(revoked.text.includes("Подключите ПараГраф"));
});

test("an existing unmodified JPEG remains readable as foreground content during rollout", async () => {
  const old = {...snapshot(), image: "/9j/4AAQSkZJRgAB"};
  const result = await runWidget({respond: () => old});
  assert.equal(result.widgets.length, 1);
  assert.equal(result.images.length, 1);
});

test("the widget distinguishes a network outage from a pending schedule and keeps the device connected", async () => {
  const offline = await runWidget({respond: () => { throw new Error("offline"); }});
  assert.ok(offline.text.includes("Нет связи"));
  assert.equal(offline.keychain.has(accountKey), true);
  const pending = await runWidget({respond: () => ({ok: false, error: "pending"})});
  assert.ok(pending.text.includes("Сервер обновляет расписание группы."));
  assert.equal(pending.keychain.has(accountKey), true);
});
