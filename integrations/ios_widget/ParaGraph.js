// Variables used by Scriptable.
// icon-color: gray; icon-glyph: calendar;

const BOT = "__PARAGRAPH_BOT_URL__";
const APP_STORE = "https://apps.apple.com/ru/app/scriptable/id1405459188";
const ACCOUNT = "paragraph-ios-widget-v1";
const ENDPOINT = /^https:\/\/script\.google\.com\/macros\/s\/[A-Za-z0-9_-]{20,220}\/exec$/;
const PAIR = /^([a-f0-9]{32})\.([a-f0-9]{64})$/;
const FAMILIES = ["small", "medium", "large"];
const MINUTES = 60 * 1000;
const files = FileManager.local();
const accessory = config.runsInAccessoryWidget || /^accessory/.test(config.widgetFamily || "");

function cachePath(family) {
  return files.joinPath(files.documentsDirectory(), "paragraph-widget-" + family + ".json");
}

function clearCache() {
  for (const family of FAMILIES) {
    const path = cachePath(family);
    try { if (files.fileExists(path)) files.remove(path); } catch (_) {}
  }
}

function readCache(family) {
  const path = cachePath(family);
  try { return files.fileExists(path) ? JSON.parse(files.readString(path)) : null; } catch (_) { return null; }
}

async function request(endpoint, body) {
  if (!ENDPOINT.test(endpoint)) throw new Error("Проверьте ссылку из ПараГрафа.");
  const call = new Request(endpoint);
  call.method = "POST";
  call.headers = {"Content-Type": "application/json"};
  call.timeoutInterval = config.runsInWidget ? 10 : 20;
  call.body = JSON.stringify(body);
  return await call.loadJSON();
}

function setupInput(value) {
  const [endpoint, code, rest] = String(value || "").trim().split("#");
  return !rest && ENDPOINT.test(endpoint || "") && PAIR.test(code || "") ? {endpoint, code} : null;
}

async function alert(title, message) {
  const sheet = new Alert();
  sheet.title = title;
  sheet.message = message;
  sheet.addAction("Понятно");
  await sheet.presentAlert();
}

async function register(endpoint, code) {
  const parts = PAIR.exec(code || "");
  if (!parts || !ENDPOINT.test(endpoint || "")) {
    throw new Error("Откройте свежую ссылку из раздела «Виджет iPhone».");
  }
  let result;
  try { result = await request(endpoint, {op: "redeem", device: parts[1], setup: parts[2]}); }
  catch (_) { throw new Error("Не удалось связаться с Google. Откройте свежую ссылку из бота после восстановления сети."); }
  if (result?.error === "setup_expired") {
    throw new Error("Ссылка уже использована или устарела. Нажмите «Подключить виджет» в боте.");
  }
  if (result?.error === "busy") throw new Error("Google ещё обрабатывает запрос. Попробуйте открыть эту ссылку снова.");
  if (!result?.ok || result.device !== parts[1] || !/^[a-f0-9]{64}$/.test(result.token || "")) {
    throw new Error("Сервис виджетов не подтвердил подключение. Попробуйте позже.");
  }
  clearCache();
  Keychain.set(ACCOUNT, JSON.stringify({endpoint, device: result.device, token: result.token}));
}

function account() {
  try { return Keychain.contains(ACCOUNT) ? JSON.parse(Keychain.get(ACCOUNT)) : null; } catch (_) { return null; }
}

function text(container, value, size, weight = "regular", muted = false, lines = 1) {
  const label = container.addText(value);
  label.font = weight === "bold" ? Font.boldSystemFont(size) : Font.systemFont(size);
  label.textColor = muted ? new Color("#dde1eb") : Color.white();
  label.lineLimit = lines;
  label.minimumScaleFactor = .75;
  return label;
}

function placeholder(widget, title, detail) {
  widget.backgroundColor = new Color("#151921");
  if (config.widgetFamily === "accessoryInline") {
    text(widget, title, 13, "bold");
    return;
  }
  widget.setPadding(18, 18, 18, 18);
  text(widget, title, 19, "bold");
  widget.addSpacer(7);
  text(widget, detail, 13, "regular", true, 3);
}

function nativeLayout(imageData) {
  try {
    const bytes = imageData.getBytes();
    if (bytes[0] !== 255 || bytes[1] !== 216 || bytes[2] !== 255 || bytes[3] !== 254) return null;
    const end = 4 + bytes[4] * 256 + bytes[5];
    if (end > bytes.length || end <= 6) return null;
    const comment = Data.fromBytes(bytes.slice(6, end)).toRawString("UTF-8");
    if (!comment || !comment.startsWith("ParaGraph:")) return null;
    const layout = JSON.parse(comment.slice("ParaGraph:".length));
    if (layout.version !== 2 || !Array.isArray(layout.rows)) return null;
    return layout;
  } catch (_) {
    return null;
  }
}

function drawSchedule(widget, layout, family) {
  const first = layout.rows[0];
  if (config.widgetFamily === "accessoryInline") {
    text(widget, first ? `${first.time} · ${first.subject}` : layout.status, 13);
    return;
  }
  if (config.widgetFamily === "accessoryCircular") {
    const start = first && first.time.match(/^\d{1,2}:\d{2}/);
    text(widget, start ? start[0] : "Пар нет", 14, "bold").centerAlignText();
    text(widget, first && first.number ? `Пара ${first.number}` : layout.group, 10).centerAlignText();
    return;
  }
  if (accessory) {
    text(widget, `${layout.group} · ${layout.status}`, 11, "bold");
    if (first) {
      text(widget, first.subject, 13, "bold");
      text(widget, first.time, 11);
    }
    return;
  }
  const small = family === "small";
  widget.setPadding(11, 12, 11, 12);
  widget.spacing = 4;
  const heading = widget.addStack();
  heading.layoutHorizontally();
  heading.centerAlignContent();
  text(heading, layout.group, small ? 13 : 15, "bold");
  heading.addSpacer();
  text(heading, layout.day, 10, "regular", true);
  if (layout.status) text(widget, layout.status, small ? 10 : 11, "regular", true);
  if (!first) {
    widget.addSpacer();
    return;
  }
  const dense = family === "large" && layout.rows.length > 6;
  for (const row of layout.rows) {
    const card = widget.addStack();
    card.layoutVertically();
    card.setPadding(dense ? 2 : 4, 8, dense ? 2 : 4, 8);
    card.spacing = 1;
    card.cornerRadius = 9;
    card.backgroundColor = new Color("#ffffff", row.mood === "current" ? 0.19 : 0.08);
    card.borderColor = new Color("#ffffff", row.mood === "current" ? 0.42 : 0.16);
    card.borderWidth = 0.5;
    const timeLabel = [row.number ? `${row.number}.` : "", row.time, row.chip].filter(Boolean).join(" ");
    const detail = [timeLabel, row.detail].filter(Boolean).join(" · ");
    if (small) {
      text(card, timeLabel, 11, "regular", true);
      text(card, row.subject, 16, "bold", false, 2);
      if (row.detail) text(card, row.detail, 10, "regular", true);
    } else {
      const title = card.addStack();
      title.layoutHorizontally();
      text(title, row.subject, dense ? 12 : 14, "bold");
      title.addSpacer();
      text(card, detail, dense ? 9 : 10, "regular", true);
    }
  }
  if (layout.more) text(widget, `Ещё ${layout.more} · в расписании`, 10, "regular", true);
  widget.addSpacer();
}

async function loadCard(current, family) {
  let saved = readCache(family);
  let issue = "";
  try {
    const answer = await request(current.endpoint, {op: "read", device: current.device, token: current.token,
      family, revision: saved && saved.revision});
    if (answer.ok && typeof answer.image === "string" && answer.image.startsWith("/9j/")
        && Number.isFinite(answer.until)) {
      saved = answer;
    } else if (answer.ok && answer.unchanged && saved) {
      saved.refresh = answer.refresh;
      saved.until = answer.until;
    } else if (answer.error === "denied") {
      return {denied: true};
    } else {
      issue = answer.error === "pending" ? "pending" : "network";
    }
    if (saved && answer.ok) files.writeString(cachePath(family), JSON.stringify(saved));
  } catch (_) {
    issue = "network";
  }
  return {saved, issue};
}

function display(family, result) {
  const widget = new ListWidget();
  widget.setPadding(0, 0, 0, 0);
  widget.backgroundColor = new Color("#151921");
  widget.url = BOT.startsWith("https://t.me/") ? BOT : APP_STORE;
  if (!result || result.denied) {
    placeholder(widget, "Подключите ПараГраф", "Откройте «Виджет iPhone» в Telegram.");
    widget.refreshAfterDate = new Date(Date.now() + 30 * MINUTES);
    return widget;
  }
  const {saved} = result;
  const now = Date.now();
  if (saved && saved.until * 1000 > now) {
    try {
      const data = Data.fromBase64String(saved.image);
      const layout = nativeLayout(data);
      const showArtwork = /^(?:карточка|card)$/i.test(String(args.widgetParameter || "").trim());
      const picture = !accessory && (!layout || showArtwork) ? Image.fromData(data) : null;
      if (picture) {
        const element = widget.addImage(picture);
        element.resizable = true;
        element.applyFillingContentMode();
        element.centerAlignImage();
      } else if (layout) {
        drawSchedule(widget, layout, family);
      } else {
        placeholder(widget, "Расписание", "Откройте виджет после обновления.");
      }
      const after = Number.isFinite(saved.refresh) ? saved.refresh * 1000 + 30000 : now + 30 * MINUTES;
      widget.refreshAfterDate = new Date(Math.max(now + 15 * MINUTES, Math.min(after, now + 60 * MINUTES)));
      return widget;
    } catch (_) {}
  }
  if (result.issue === "network") {
    placeholder(widget, "Нет связи", "Откройте ParaGraph в Scriptable, чтобы обновить расписание.");
  } else {
    placeholder(widget, "Расписание", "Сервер обновляет расписание группы.");
  }
  widget.refreshAfterDate = new Date(now + 15 * MINUTES);
  return widget;
}

async function main() {
  const query = args.queryParameters || {};
  if (!config.runsInWidget && query.setup) {
    try { await register(query.endpoint, query.setup); }
    catch (error) { await alert("Подключение", String(error.message || "Попробуйте ещё раз.")); return; }
    await alert("Группа подключена", "На экране «Домой» добавьте виджет Scriptable. В его настройках выберите ParaGraph.");
  } else if (!config.runsInWidget && !account()) {
    const sheet = new Alert();
    sheet.title = "Подключить ПараГраф";
    sheet.message = "Можно открыть персональную ссылку кнопкой в Telegram или вставить её здесь.";
    sheet.addTextField("Ссылка из бота");
    sheet.addAction("Подключить");
    sheet.addCancelAction("Закрыть");
    if (await sheet.presentAlert() < 0) return;
    const pair = setupInput(sheet.textFieldValue(0));
    if (!pair) { await alert("Нужна ссылка из бота", "Откройте «Виджет iPhone» → «Подключить виджет»."); return; }
    try { await register(pair.endpoint, pair.code); }
    catch (error) { await alert("Подключение", String(error.message || "Попробуйте ещё раз.")); return; }
    await alert("Группа подключена", "Добавьте виджет Scriptable на экран «Домой» и выберите ParaGraph.");
  }
  const aliases = {accessoryRectangular: "medium", accessoryCircular: "small", accessoryInline: "small",
    extraLarge: "large", extraLargePortrait: "large"};
  const reported = aliases[config.widgetFamily] || config.widgetFamily;
  const family = FAMILIES.includes(reported) ? reported : "large";
  const current = account();
  let result;
  if (current) {
    if (config.runsInWidget) {
      result = await loadCard(current, family);
    } else {
      const cards = await Promise.all(FAMILIES.map(size => loadCard(current, size)));
      result = cards.some(card => card.denied) ? {denied: true} : cards[FAMILIES.indexOf(family)];
    }
    if (result.denied) {
      Keychain.remove(ACCOUNT);
      clearCache();
    }
  }
  const widget = display(family, result);
  if (config.runsInWidget) Script.setWidget(widget);
  else await widget.presentLarge();
}

await main();
Script.complete();
