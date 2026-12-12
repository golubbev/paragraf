const FORMAT = 1;
const KEY = /^[a-f0-9]{32}$/;
const HASH = /^[a-f0-9]{64}$/;
const FAMILY = ["small", "medium", "large"];

function payload_(value) {
  return ContentService.createTextOutput(JSON.stringify(value)).setMimeType(ContentService.MimeType.JSON);
}

function equal_(left, right) {
  if (typeof left !== "string" || typeof right !== "string" || left.length !== right.length) return false;
  let different = 0;
  for (let index = 0; index < left.length; index++) different |= left.charCodeAt(index) ^ right.charCodeAt(index);
  return different === 0;
}

function digest_(value) {
  return Utilities.computeDigest(Utilities.DigestAlgorithm.SHA_256, value, Utilities.Charset.UTF_8)
    .map(byte => ((byte + 256) % 256).toString(16).padStart(2, "0")).join("");
}

function synchronized_(operation) {
  const lock = LockService.getScriptLock();
  if (!lock.tryLock(4000)) return {ok: false, error: "busy"};
  try { return operation(); } finally { lock.releaseLock(); }
}

function folder_(store) {
  const id = store.getProperty("WIDGET_FOLDER");
  if (id) return id;
  const folder = Drive.Files.create({name: "ПараГраф · виджеты", mimeType: "application/vnd.google-apps.folder"});
  store.setProperty("WIDGET_FOLDER", folder.id);
  return folder.id;
}

function snapshotFile_(id) {
  const url = "https://www.googleapis.com/drive/v3/files/" + encodeURIComponent(id) + "?alt=media";
  const response = UrlFetchApp.fetch(url, {headers: {Authorization: "Bearer " + ScriptApp.getOAuthToken()},
    followRedirects: false});
  return JSON.parse(response.getContentText("UTF-8"));
}

function record_(store, key) {
  const value = store.getProperty(key);
  return value ? JSON.parse(value) : null;
}

function publish_(store, input, now) {
  const snapshot = input.snapshot;
  if (!KEY.test(input.group || "") || !snapshot || !HASH.test(snapshot.revision || "") ||
      !/^\d{4}-\d{2}-\d{2}$/.test(snapshot.day || "") ||
      !Number.isInteger(snapshot.until) || snapshot.until <= now || snapshot.until > now + 90000 ||
      !Number.isInteger(snapshot.refresh) || snapshot.refresh > snapshot.until ||
      !snapshot.images || FAMILY.some(size => typeof snapshot.images[size] !== "string" ||
        !snapshot.images[size].startsWith("/9j/") || snapshot.images[size].length > 450000)) {
    return {ok: false, error: "invalid_snapshot"};
  }
  const key = "group_" + input.group;
  const previous = record_(store, key);
  const name = input.group + ".json";
  const blob = Utilities.newBlob(JSON.stringify(snapshot), "application/json", name);
  const file = previous ? Drive.Files.update({}, previous.file, blob, {fields: "id"})
    : Drive.Files.create({name, parents: [folder_(store)]}, blob, {fields: "id"});
  store.setProperty(key, JSON.stringify({file: file.id, revision: snapshot.revision,
    until: snapshot.until, refresh: snapshot.refresh}));
  return {ok: true};
}

function redeem_(store, input, now) {
  return synchronized_(() => {
    const key = "device_" + input.device;
    const binding = record_(store, key);
    if (!binding || !binding.setup || binding.expires <= now || !equal_(binding.setup, digest_(input.setup))) {
      return {ok: false, error: "setup_expired"};
    }
    const token = (Utilities.getUuid() + Utilities.getUuid()).replace(/-/g, "").toLowerCase();
    delete binding.setup;
    delete binding.expires;
    binding.read = digest_(token);
    store.setProperty(key, JSON.stringify(binding));
    return {ok: true, device: input.device, token};
  });
}

function read_(store, input, now) {
  const binding = record_(store, "device_" + input.device);
  if (!binding || !binding.read || !equal_(binding.read, digest_(input.token))) return {ok: false, error: "denied"};
  const meta = record_(store, "group_" + binding.group);
  if (!meta || meta.until <= now) return {ok: false, error: "pending"};
  if (input.revision === meta.revision) {
    return {ok: true, unchanged: true, refresh: meta.refresh, until: meta.until};
  }
  const snapshot = snapshotFile_(meta.file);
  return {ok: true, day: snapshot.day, revision: snapshot.revision, refresh: snapshot.refresh,
    until: snapshot.until, image: snapshot.images[input.family]};
}

function status_(store, devices, now) {
  const counts = {ready: 0, setup: 0, expired: 0, missing: 0, snapshot: 0};
  devices.forEach(device => {
    const binding = record_(store, "device_" + device);
    if (!binding) counts.missing++;
    else if (!binding.read) counts[binding.expires > now ? "setup" : "expired"]++;
    else {
      const meta = record_(store, "group_" + binding.group);
      counts[meta && meta.until > now ? "ready" : "snapshot"]++;
    }
  });
  return {ok: true, counts};
}

function doPost(event) {
  try {
    const body = event && event.postData && event.postData.contents;
    if (typeof body !== "string" || body.length > 1500000) return payload_({ok: false, error: "invalid"});
    const input = JSON.parse(body);
    const store = PropertiesService.getScriptProperties();
    const now = Math.floor(Date.now()/1000);
    if (input.op === "redeem" && KEY.test(input.device || "") && HASH.test(input.setup || "")) {
      return payload_(redeem_(store, input, now));
    }
    if (input.op === "read" && KEY.test(input.device || "") && HASH.test(input.token || "") &&
        FAMILY.includes(input.family)) {
      return payload_(read_(store, input, now));
    }
    const secret = store.getProperty("WIDGET_SECRET");
    if (!secret || !/^[A-Za-z0-9_-]{43,120}$/.test(secret) || !equal_(secret, input.secret)) {
      return payload_({ok: false, error: "denied"});
    }
    if (input.op === "ping") return payload_(synchronized_(() => { folder_(store); return {ok: true, format: FORMAT}; }));
    if (input.op === "status" && Array.isArray(input.devices) && input.devices.length <= 100 &&
        input.devices.every(device => typeof device === "string" && KEY.test(device))) {
      return payload_(status_(store, input.devices, now));
    }
    if (input.op === "publish") return payload_(synchronized_(() => publish_(store, input, now)));
    if (input.op === "bind" && KEY.test(input.device || "") && KEY.test(input.group || "") &&
        HASH.test(input.digest || "") && Number.isInteger(input.expires) &&
        input.expires > now && input.expires <= now + 1210) {
      return payload_(synchronized_(() => {
        const key = "device_" + input.device;
        const previous = record_(store, key);
        const next = {
          group: input.group, setup: input.digest, expires: input.expires,
        };
        if (previous && equal_(previous.group, next.group) && previous.read) next.read = previous.read;
        store.setProperty(key, JSON.stringify(next));
        return {ok: true};
      }));
    }
    if (input.op === "revoke" && Array.isArray(input.devices) && input.devices.length <= 100 &&
        input.devices.every(device => typeof device === "string" && KEY.test(device))) {
      return payload_(synchronized_(() => {
        input.devices.forEach(device => store.deleteProperty("device_" + device));
        return {ok: true};
      }));
    }
    return payload_({ok: false, error: "invalid"});
  } catch (_) {
    return payload_({ok: false, error: "unavailable"});
  }
}

function doGet() {
  const endpoint = JSON.stringify(ScriptApp.getService().getUrl()).replace(/</g, "\\u003c");
  return HtmlService.createHtmlOutput(`<!doctype html>
    <html lang="ru"><head><meta charset="utf-8"><style>
    body{margin:0;padding:40px 24px;background:#11141a;color:#f7f8fb;font:17px -apple-system,BlinkMacSystemFont,sans-serif}
    main{max-width:420px;margin:auto} h1{font-size:38px;letter-spacing:-.03em} p{line-height:1.55;color:#c5cbd6}
    a{display:block;margin:16px 0;padding:14px 18px;border:1px solid #6f7683;border-radius:20px;text-align:center;color:#fff;text-decoration:none;background:#242a34}
    a.primary{background:#eef1f7;color:#151921} [hidden]{display:none}
    </style></head>
    <body><main><h1>ПараГраф</h1><p id="status">Открываем настройку расписания на iPhone.</p>
    <a class="primary" id="pair" target="_blank" hidden>Открыть Scriptable</a>
    <a href="https://apps.apple.com/ru/app/scriptable/id1405459188" target="_blank">Scriptable в App Store</a>
    <p>Если кнопка не открывает приложение, откройте ссылку из Telegram в Safari. Файл ParaGraph сначала нужно импортировать из бота.</p>
    </main><script>
    const endpoint = ${endpoint};
    google.script.url.getLocation(function(location) {
      const code = String(location.hash || '').replace(/^#/, '');
      if (!/^[a-f0-9]{32}\\.[a-f0-9]{64}$/.test(code)) {
        document.querySelector('#status').textContent = 'Для подключения откройте персональную ссылку из бота.';
        return;
      }
      const button = document.querySelector('#pair');
      button.href = 'scriptable:///run/ParaGraph?endpoint=' + encodeURIComponent(endpoint) + '&setup=' + encodeURIComponent(code);
      button.hidden = false;
    });
    </script></body></html>`).setTitle("ПараГраф · виджет iPhone").addMetaTag("viewport", "width=device-width, initial-scale=1");
}
