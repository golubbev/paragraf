const assert = require("node:assert/strict");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../integrations/android_widget/ParaGraph Android.js"), "utf8");
const accountKey = "paragraph-android-widget-v1";
const endpoint = "https://script.google.com/macros/s/AKfycbx_fixture_testing_only/exec";
const device = "a".repeat(32);
const token = "b".repeat(64);
const setup = "c".repeat(64);
const revision = "d".repeat(64);
const image = "/9j/4AAQSkZJRgAB";
const link = endpoint + "#" + device + "." + setup;
const stamp = Math.floor(Date.now() / 1000);

function card(overrides = {}) {
  return {ok: true, image, revision, refresh: stamp + 600, until: stamp + 3600, ...overrides};
}

async function run({cache = new Map(), connected = true, embedded = "", inWidget = true,
                    family = "medium", choices = [], pasted = "", respond = card} = {}) {
  const calls = [];
  const keychain = new Map(connected ? [[accountKey, JSON.stringify({endpoint, device, token})]] : []);
  const widgets = [];
  const fileStore = {
    joinPath: (dir, filename) => dir + "/" + filename,
    documentsDirectory: () => "/cache",
    fileExists: key => cache.has(key),
    readString: key => cache.get(key),
    writeString: (key, value) => cache.set(key, value),
    remove: key => cache.delete(key),
  };

  class Widget {
    constructor() { this.labels = []; this.images = []; }
    setPadding() {}
    addText(value) { this.labels.push(value); return {}; }
    addImage(image) {
      this.images.push(image);
      return {applyFittingContentMode() {}, centerAlignImage() {}};
    }
    presentSmall() { widgets.push({family: "small", view: this}); }
    presentMedium() { widgets.push({family: "medium", view: this}); }
    presentLarge() { widgets.push({family: "large", view: this}); }
  }
  class Alert {
    addAction() {}
    addCancelAction() {}
    addTextField() {}
    textFieldValue() { return pasted; }
    async presentAlert() { return choices.shift() ?? -1; }
  }
  class Request {
    constructor(url) { this.url = url; }
    async loadJSON() {
      assert.equal(this.url, endpoint);
      assert.equal(this.method, "POST");
      assert.equal(this.headers["Content-Type"], "application/json");
      const redirect = {url: "https://script.googleusercontent.com/macros/echo?fixture", method: "GET"};
      assert.equal(this.onRedirect(redirect), redirect);
      assert.throws(() => this.onRedirect({...redirect, url: "https://example.test/echo"}));
      assert.throws(() => this.onRedirect({...redirect, method: "POST"}));
      const body = JSON.parse(this.body);
      calls.push(body);
      return respond(body);
    }
  }

  const context = {
    Alert, Request, Image: class {constructor(data, type) { this.data = data; this.type = type; }},
    config: {runsInWidget: inWidget, widgetFamily: family},
    FileManager: {local: () => fileStore},
    Keychain: {get: key => keychain.get(key), set: (key, value) => keychain.set(key, value),
               remove: key => keychain.delete(key)},
    ListWidget: Widget, Color: class {static white() { return "white"; }},
    Font: {boldSystemFont: size => size, systemFont: size => size},
    Data: {fromBase64String: value => value},
    Script: {setWidget: view => widgets.push({family, view}), complete() {}},
  };
  const script = source.replace('const INITIAL_LINK = "";', 'const INITIAL_LINK = ' + JSON.stringify(embedded) + ';');
  await vm.runInNewContext("(async () => {" + script + "})()", context);
  return {calls, widgets, keychain};
}

test("the personalized script redeems its setup and previews the selected size", async () => {
  const result = await run({
    connected: false, embedded: link, inWidget: false, choices: [2],
    respond: body => body.op === "redeem" ? {ok: true, device, token} : card(),
  });
  assert.deepEqual(result.calls, [
    {op: "redeem", device, setup},
    {op: "read", device, token, family: "large"},
  ]);
  assert.equal(result.widgets[0].family, "large");
  assert.equal(result.widgets[0].view.images[0].data, image);
  assert.equal(result.widgets[0].view.images[0].type, "image/jpeg");
  assert.equal(result.widgets[0].view.url, "https://t.me/paragraffbot?start=ios_schedule");
});

test("the GitHub script reconnects with a pasted link and uses a separate Android key", async () => {
  const result = await run({
    inWidget: false, choices: [3, 0], pasted: link,
    respond: body => body.op === "redeem" ? {ok: true, device, token: setup} : card(),
  });
  assert.deepEqual(result.calls.map(call => call.op), ["redeem", "read"]);
  assert.equal(result.calls[1].token, setup);
  assert.equal(result.widgets[0].family, "medium");
  assert.equal(result.keychain.has("paragraph-ios-widget-v1"), false);
});

test("each Android size fetches and caches its own graphic until the end of the day", async () => {
  const cache = new Map();
  for (const family of ["small", "medium", "large"]) {
    const fresh = await run({family, cache});
    assert.equal(fresh.calls[0].family, family);
    assert.equal(fresh.widgets[0].view.images.length, 1);
  }
  const offline = await run({cache, respond() { throw new Error("offline"); }});
  assert.equal(offline.calls[0].revision, revision);
  assert.equal(offline.widgets[0].view.images.length, 1);

  await run({cache, respond: () => card({until: stamp - 1})});
  const expired = await run({cache, respond: () => ({error: "pending"})});
  assert.equal(expired.widgets[0].view.images.length, 0);
  assert.ok(expired.widgets[0].view.labels.includes("Сервер готовит карточку группы."));
});

test("revoked credentials and cached cards disappear from the widget", async () => {
  const cache = new Map();
  await run({cache});
  const denied = await run({cache, respond: () => ({error: "denied"})});
  assert.equal(cache.size, 0);
  assert.equal(denied.keychain.has(accountKey), false);
  assert.ok(denied.widgets[0].view.labels.includes("Подключите ПараГраф"));
  assert.equal(denied.widgets[0].view.url, "https://t.me/paragraffbot?start=android_widget");
});
