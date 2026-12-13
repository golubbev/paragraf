// ParaGraph for Scriptable Android 0.2.1 or later.
const BOT = "https://t.me/paragraffbot";
const INITIAL_LINK = "";
const ACCOUNT = "paragraph-android-widget-v1";
const ENDPOINT = /^https:\/\/script\.google\.com\/macros\/s\/[A-Za-z0-9_-]{20,220}\/exec$/;
const GOOGLE_RESPONSE = /^https:\/\/script\.googleusercontent\.com\/macros\/echo(?:\?|$)/;
const DEVICE = /^[a-f0-9]{32}$/;
const HASH = /^[a-f0-9]{64}$/;
const FAMILIES = ["small", "medium", "large"];
const MINUTE = 60000;
const files = FileManager.local();

function bindingFrom(link) {
  const [endpoint, code, trailing] = String(link || "").trim().split("#");
  const [device, setup, extra] = (code || "").split(".");
  if (trailing !== undefined || extra !== undefined || !ENDPOINT.test(endpoint) ||
      !DEVICE.test(device || "") || !HASH.test(setup || "")) return null;
  return {endpoint, device, setup};
}

async function request(endpoint, body) {
  const call = new Request(endpoint);
  call.method = "POST";
  call.headers = {"Content-Type": "application/json"};
  call.body = JSON.stringify(body);
  call.timeoutInterval = 10;
  call.onRedirect = redirect => {
    // Apps Script serves ContentService output on a separate Google host.
    if (!GOOGLE_RESPONSE.test(redirect.url) || redirect.method !== "GET") {
      throw new Error("Сервис вернул неожиданный адрес.");
    }
    return redirect;
  };
  return await call.loadJSON();
}

function account() {
  try {
    const saved = JSON.parse(Keychain.get(ACCOUNT));
    if (ENDPOINT.test(saved.endpoint) && DEVICE.test(saved.device) && HASH.test(saved.token)) return saved;
  } catch (_) {}
  return null;
}

function cachePath(family) {
  return files.joinPath(files.documentsDirectory(), "paragraph-android-" + family + ".json");
}

function clearCache() {
  for (const family of FAMILIES) {
    try {
      const path = cachePath(family);
      if (files.fileExists(path)) files.remove(path);
    } catch (_) {}
  }
}

function cachedCard(family, device) {
  try {
    const saved = JSON.parse(files.readString(cachePath(family)));
    if (saved.device === device && HASH.test(saved.revision) && typeof saved.image === "string" &&
        saved.image.startsWith("/9j/") && Number.isFinite(saved.until)) return saved;
  } catch (_) {}
  return null;
}

async function enroll(binding) {
  let response;
  try {
    response = await request(binding.endpoint, {op: "redeem", device: binding.device, setup: binding.setup});
  } catch (_) {
    throw new Error("Не удалось связаться с сервером. Проверьте сеть и запустите скрипт снова.");
  }
  if (response?.error === "setup_expired") throw new Error("Ссылка истекла или уже использована. Возьмите новую в боте.");
  if (!response?.ok || response.device !== binding.device || !HASH.test(response.token || "")) {
    throw new Error("Не удалось привязать Android. Попробуйте ещё раз.");
  }
  Keychain.set(ACCOUNT, JSON.stringify({endpoint: binding.endpoint, device: binding.device, token: response.token}));
  clearCache();
}

async function loadCard(current, family) {
  let saved = cachedCard(family, current.device);
  try {
    const answer = await request(current.endpoint, {
      op: "read", device: current.device, token: current.token, family, revision: saved?.revision,
    });
    if (answer?.error === "denied") {
      Keychain.remove(ACCOUNT);
      clearCache();
      return {issue: "connect"};
    }
    if (answer?.ok && answer.unchanged && saved && Number.isFinite(answer.until)) {
      saved = {...saved, refresh: answer.refresh, until: answer.until};
    } else if (answer?.ok && typeof answer.image === "string" && answer.image.startsWith("/9j/") &&
               HASH.test(answer.revision || "") && Number.isFinite(answer.until)) {
      saved = {device: current.device, image: answer.image, revision: answer.revision,
               refresh: answer.refresh, until: answer.until};
    } else {
      return {saved, issue: answer?.error === "pending" ? "pending" : "network"};
    }
    try { files.writeString(cachePath(family), JSON.stringify(saved)); } catch (_) {}
    return {saved};
  } catch (_) {
    return {saved, issue: "network"};
  }
}

function display({saved, issue} = {issue: "connect"}) {
  const widget = new ListWidget();
  widget.backgroundColor = new Color("#151921");
  widget.url = BOT + "?start=ios_schedule";
  const now = Date.now();
  if (saved && saved.until * 1000 > now) {
    try {
      const data = Data.fromBase64String(saved.image);
      if (!data) throw new Error("Карточка не прочитана.");
      widget.setPadding(0, 0, 0, 0);
      const artwork = widget.addImage(new Image(data, "image/jpeg"));
      artwork.resizable = true;
      artwork.applyFittingContentMode();
      artwork.centerAlignImage();
      const next = Number.isFinite(saved.refresh) ? saved.refresh * 1000 + 30000 : now + 30 * MINUTE;
      widget.refreshAfterDate = new Date(Math.max(now + 15 * MINUTE, Math.min(next, now + 60 * MINUTE)));
      return widget;
    } catch (_) {}
  }
  widget.setPadding(12, 12, 12, 12);
  widget.spacing = 5;
  const messages = {
    connect: ["Подключите ПараГраф", "Откройте «Виджет Android» в Telegram."],
    network: ["Нет связи", "Запустите ParaGraph Android, чтобы обновить виджет."],
    pending: ["Расписание", "Сервер готовит карточку группы."],
  };
  const [title, detail] = messages[issue] || messages.pending;
  if (issue === "connect") widget.url = BOT + "?start=android_widget";
  const heading = widget.addText(title);
  heading.font = Font.boldSystemFont(16);
  heading.textColor = Color.white();
  heading.lineLimit = 2;
  const hint = widget.addText(detail);
  hint.font = Font.systemFont(12);
  hint.textColor = new Color("#dde1eb");
  hint.lineLimit = 3;
  widget.refreshAfterDate = new Date(now + 15 * MINUTE);
  return widget;
}

async function notice(message) {
  const sheet = new Alert();
  sheet.title = "Виджет ПараГрафа";
  sheet.message = message;
  sheet.addAction("Понятно");
  await sheet.presentAlert();
}

async function askForBinding() {
  const sheet = new Alert();
  sheet.title = "Подключить ПараГраф";
  sheet.message = "В боте откройте «Настройки» → «Виджет Android» и скопируйте ссылку для привязки.";
  sheet.addTextField("Вставьте ссылку");
  sheet.addAction("Подключить");
  sheet.addCancelAction("Закрыть");
  if (await sheet.presentAlert() < 0) return false;
  const binding = bindingFrom(sheet.textFieldValue(0));
  if (!binding) {
    await notice("Нужна полная ссылка для Android из ПараГрафа.");
    return false;
  }
  try {
    await enroll(binding);
    return true;
  } catch (error) {
    await notice(error.message);
    return false;
  }
}

async function pickFamily() {
  const sheet = new Alert();
  sheet.title = "Размер виджета";
  sheet.message = "После предпросмотра нажмите «Добавить на главный экран».";
  for (const label of ["Одна пара", "Ближайшие пары", "Расписание на день", "Подключить заново"]) sheet.addAction(label);
  sheet.addCancelAction("Закрыть");
  const choice = await sheet.presentAlert();
  if (choice === FAMILIES.length) return await askForBinding() ? "medium" : null;
  return FAMILIES[choice] || null;
}

async function main() {
  if (config.runsInWidget) {
    const family = FAMILIES.includes(config.widgetFamily) ? config.widgetFamily : "medium";
    const current = account();
    Script.setWidget(display(current ? await loadCard(current, family) : undefined));
    return;
  }

  if (!account()) {
    const embedded = bindingFrom(INITIAL_LINK);
    if (embedded) {
      try { await enroll(embedded); } catch (error) { await notice(error.message); }
    }
    if (!account() && !await askForBinding()) return;
  }
  const family = await pickFamily();
  if (!family) return;
  const widget = display(await loadCard(account(), family));
  const preview = {small: "presentSmall", medium: "presentMedium", large: "presentLarge"};
  await widget[preview[family]]();
}

await main();
Script.complete();
