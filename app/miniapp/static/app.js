"use strict";

const telegram = window.Telegram?.WebApp;
const demo = document.documentElement.dataset.mode === "preview";
const byId = (id) => document.getElementById(id);
const status = byId("status");
const dashboard = byId("dashboard");
const refresh = byId("refresh");
const cdzLink = byId("cdz-link");
const workflow = byId("function-panel");
const panelStatus = byId("panel-status");
let screen = null;
let working = false;
let cardUrl = null;
const number = new Intl.NumberFormat("ru-RU");
const time = new Intl.DateTimeFormat("ru-RU", {hour: "2-digit", minute: "2-digit"});

function renderList(container, entries, row) {
    container.replaceChildren(...entries.map((entry) => {
        const [label, value, style] = row(entry);
        const item = document.createElement("li");
        const name = document.createElement("span");
        const detail = document.createElement("strong");
        name.textContent = label;
        detail.textContent = value;
        detail.className = style || "";
        item.append(name, detail);
        return item;
    }));
}

function show(data) {
    for (const id of ["users", "chats", "unassigned"]) {
        byId(id).textContent = number.format(data[id]);
    }
    byId("preview").hidden = !demo;
    const beta = byId("beta");
    beta.textContent = data.beta_open ? "Бета открыта" : "По приглашениям";
    beta.classList.toggle("active", data.beta_open);
    byId("updated").textContent = `Обновлено в ${time.format(new Date(data.updated_at * 1000))}`;
    byId("group-count").textContent = data.group_count > data.groups.length
        ? `${number.format(data.groups.length)} из ${number.format(data.group_count)}` : number.format(data.group_count);
    renderList(byId("groups"), data.groups, (entry) => [entry.name, number.format(entry.members)]);
    byId("empty-groups").hidden = data.groups.length > 0;
    renderList(byId("providers"), data.cdz, (entry) => [
        entry.title,
        entry.connected ? "Подключён" : "Нужен вход",
        entry.connected ? "provider-status ready" : "provider-status",
    ]);
    cdzLink.hidden = !data.cdz_url;
    if (data.cdz_url) cdzLink.href = data.cdz_url;
    status.hidden = true;
    dashboard.hidden = false;
}

async function load() {
    refresh.disabled = true;
    dashboard.setAttribute("aria-busy", "true");
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), 9000);
    try {
        const headers = demo ? {} : {Authorization: `tma ${telegram.initData}`};
        const response = await fetch("./api/overview", {headers, signal: controller.signal, cache: "no-store"});
        const payload = await response.json();
        if (!response.ok) {
            if (response.status === 401 || response.status === 403) {
                dashboard.hidden = true;
                refresh.hidden = true;
            }
            status.textContent = payload.error || "Не удалось получить данные. Попробуйте обновить.";
            status.hidden = false;
            return;
        }
        show(payload);
    } catch {
        status.textContent = "Сервер пока недоступен. Попробуйте обновить.";
        status.hidden = false;
    } finally {
        clearTimeout(timeout);
        refresh.disabled = false;
        dashboard.removeAttribute("aria-busy");
    }
}

cdzLink.addEventListener("click", (event) => {
    if (!telegram?.openTelegramLink) return;
    event.preventDefault();
    telegram.openTelegramLink(cdzLink.href);
});

function renderScreen(data) {
    screen = data;
    const [title, ...body] = data.text.split("\n");
    byId("panel-title").textContent = title;
    byId("panel-text").textContent = body.join("\n").trim();
    byId("panel-text").hidden = !byId("panel-text").textContent;
    renderCard(data);
    const content = byId("panel-buttons");
    content.replaceChildren();
    for (const [rows, links] of [[data.buttons, false], [data.links, true]]) {
        for (const row of rows) {
            const line = document.createElement("div");
            for (const [label, target] of row) {
                const key = document.createElement(links ? "a" : "button");
                key.className = "refresh";
                key.textContent = label;
                if (links) {
                    key.href = target;
                    key.target = "_blank";
                    key.rel = "noopener noreferrer";
                } else {
                    key.addEventListener("click", () => panelRequest("button", target));
                }
                line.append(key);
            }
            content.append(line);
        }
    }
    byId("panel-form").hidden = !data.input;
    byId("panel-input").value = "";
    byId("panel-handoff").hidden = !data.can_continue;
    panelStatus.hidden = !data.telegram_input;
    if (data.telegram_input) panelStatus.textContent = "Этот шаг выполняется в чате с ботом.";
}

async function renderCard(data) {
    const container = byId("panel-card");
    container.hidden = true;
    container.replaceChildren();
    if (cardUrl) URL.revokeObjectURL(cardUrl);
    cardUrl = null;
    if (!data.card || demo) return;
    try {
        const headers = {Authorization: `tma ${telegram.initData}`};
        const response = await fetch(`./api/card?view=${encodeURIComponent(data.nonce)}`, {headers, cache: "no-store"});
        if (!response.ok) return;
        const content = await response.blob();
        if (screen !== data) return;
        cardUrl = URL.createObjectURL(content);
        const isVideo = content.type === "video/mp4";
        const source = document.createElement(isVideo ? "video" : "img");
        source.src = cardUrl;
        if (isVideo) {
            source.muted = true;
            source.loop = true;
            source.playsInline = true;
            source.autoplay = true;
        } else source.alt = "Карточка из ПараГрафа";
        container.append(source);
        container.hidden = false;
    } catch { /* The full text remains visible during a media failure. */ }
}

async function panelRequest(kind, value) {
    if (working) return;
    working = true;
    dashboard.hidden = true;
    refresh.hidden = true;
    workflow.hidden = false;
    workflow.setAttribute("aria-busy", "true");
    panelStatus.textContent = "Подождите…";
    panelStatus.hidden = false;
    try {
        const headers = {"Content-Type": "application/json"};
        if (!demo) headers.Authorization = `tma ${telegram.initData}`;
        const response = await fetch("./api/panel", {method: "POST", headers, cache: "no-store",
            body: JSON.stringify({kind, value, nonce: screen?.nonce})});
        const data = await response.json();
        if (!response.ok) throw new Error(data.error || "Не удалось выполнить действие.");
        if (data.telegram_url) {
            panelStatus.textContent = "Текущий экран открыт в чате с ботом.";
            telegram.openTelegramLink(data.telegram_url);
        } else renderScreen(data);
    } catch (error) {
        panelStatus.textContent = error.message || "Не удалось выполнить действие.";
    } finally {
        workflow.removeAttribute("aria-busy");
        working = false;
    }
}

byId("open-functions").addEventListener("click", () => panelRequest("open"));
byId("panel-home").addEventListener("click", () => panelRequest("home"));
byId("panel-handoff").addEventListener("click", () => panelRequest("telegram"));
byId("panel-overview").addEventListener("click", () => {
    if (working) return;
    workflow.hidden = true;
    dashboard.hidden = false;
    refresh.hidden = false;
});
byId("panel-form").addEventListener("submit", (event) => {
    event.preventDefault();
    panelRequest("input", byId("panel-input").value);
});

if (demo || telegram?.initData) {
    if (telegram && !demo) {
        telegram.ready();
        telegram.expand();
        telegram.setHeaderColor?.("#101117");
        telegram.setBackgroundColor?.("#101117");
    }
    refresh.hidden = false;
    refresh.addEventListener("click", load);
    load();
} else {
    telegram?.ready();
    status.textContent = "Откройте Mini App кнопкой в разделе «Администрирование» ПараГрафа.";
}
