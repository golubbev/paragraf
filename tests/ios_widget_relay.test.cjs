const assert = require("node:assert/strict");
const {createHash, randomUUID} = require("node:crypto");
const {readFileSync} = require("node:fs");
const {join} = require("node:path");
const {test} = require("node:test");
const vm = require("node:vm");

const source = readFileSync(join(__dirname, "../integrations/ios_widget/Code.gs"), "utf8");
const secret = "sample_relay_secret".padEnd(43, "_");
const group = "a".repeat(32);
const device = "b".repeat(32);
const setup = "c".repeat(64);
const jpeg = "/9j/sample";

function relay() {
  const properties = new Map([["WIDGET_SECRET", secret]]);
  const files = new Map();
  const context = vm.createContext({
    PropertiesService: {getScriptProperties: () => ({
      getProperty: key => properties.get(key), setProperty: (key, value) => properties.set(key, value),
      deleteProperty: key => properties.delete(key),
    })},
    LockService: {getScriptLock: () => ({tryLock: () => true, releaseLock() {}})},
    Drive: {Files: {create(metadata, content) {
      if (content) files.set(metadata.name, content);
      return {id: content ? metadata.name : "folder"};
    }, update(_, id, content) { files.set(id, content); return {id}; }}},
    ScriptApp: {getOAuthToken: () => "test-access"},
    UrlFetchApp: {fetch: (url, options) => {
      assert.equal(options.headers.Authorization, "Bearer test-access");
      const id = new URL(url).pathname.split("/").pop();
      return {getContentText: () => files.get(id)};
    }},
    ContentService: {MimeType: {JSON: "application/json"}, createTextOutput: body => ({setMimeType: () => body})},
    Utilities: {DigestAlgorithm: {SHA_256: "sha256"}, Charset: {UTF_8: "utf8"},
      computeDigest: (_, value) => [...createHash("sha256").update(value).digest()], getUuid: randomUUID,
      newBlob: value => value},
  });
  vm.runInContext(source, context);
  return request => JSON.parse(context.doPost({postData: {contents: JSON.stringify(request)}}));
}

test("Google relay confines reads to an enrolled device and consumes the setup code", () => {
  const post = relay();
  const now = Math.floor(Date.now()/1000);
  const snapshot = {day: "2026-12-10", revision: "d".repeat(64), refresh: now+300, until: now+1800,
    images: {small: jpeg, medium: jpeg+"2", large: jpeg+"3"}};
  assert.equal(post({op: "publish", group, snapshot, secret: "incorrect"}).error, "denied");
  assert.equal(post({op: "publish", group, snapshot, secret}).ok, true);
  const digest = createHash("sha256").update(setup).digest("hex");
  assert.equal(post({op: "bind", device, group, digest, expires: now+1200, secret}).ok, true);
  const enrolled = post({op: "redeem", device, setup});
  assert.equal(enrolled.ok, true);
  assert.equal(post({op: "redeem", device, setup}).error, "setup_expired");
  const read = {op: "read", device, token: enrolled.token, family: "medium"};
  assert.equal(post({...read, device: "a".repeat(32)}).error, "denied");
  assert.equal(post(read).image, jpeg+"2");
  assert.equal(post({...read, revision: snapshot.revision}).unchanged, true);
  const replacement = "e".repeat(64);
  const newDigest = createHash("sha256").update(replacement).digest("hex");
  assert.equal(post({op: "bind", device, group, digest: newDigest, expires: now+1200, secret}).ok, true);
  assert.equal(post(read).image, jpeg+"2");
  assert.equal(post({op: "status", devices: [device], secret}).counts.ready, 1);
  const activated = post({op: "redeem", device, setup: replacement});
  assert.equal(activated.ok, true);
  assert.equal(post(read).error, "denied");
  assert.equal(post({...read, token: activated.token}).ok, true);
  assert.equal(post({op: "revoke", devices: [device], secret}).ok, true);
  assert.equal(post({...read, token: activated.token}).error, "denied");
});
