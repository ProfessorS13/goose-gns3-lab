(() => {
  "use strict";
  if (window.gooseLabApplication) return;
  const api = (document.currentScript?.dataset.panelApi || "/goose-lab").replace(/\/$/, "");
  const webPath = "/static/web-ui";
  const uuid = /^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$/i;
  const projectPath = /\/server\/([^/]+)\/project\/([^/]+)\/?$/;
  const names = {ovs: "OVS", prp: "PRP", hsr: "HSR", generic: "Схема GNS3"};
  const statuses = {opened: "Открыт", closed: "Закрыт", started: "Запущен", stopped: "Остановлен",
    suspended: "Приостановлен", starting: "Запускается"};
  let projects = new Map(), loaded = false, lookup, lookupError = "";
  let shell, dialog, catalogBody, currentUrl = "";

  function node(tag, value, className) {
    const item = document.createElement(tag);
    if (value !== undefined) item.textContent = value;
    if (className) item.className = className;
    return item;
  }

  function button(label, click) {
    const control = node("button", label);
    control.type = "button";
    control.onclick = click;
    return control;
  }

  function currentProject() {
    const match = projectPath.exec(location.pathname);
    return match && localServerIds().includes(match[1]) && uuid.test(match[2]) ? match[2].toLowerCase() : null;
  }

  function localServerIds() {
    try {
      // GNS3 Web 2.2 assigns these IDs in each browser profile. A remote server can have ID 1.
      const keys = (localStorage.getItem("serverIds") || "").split(",").filter(key => /^server-\d+$/.test(key));
      return keys.filter(key => {
        const server = JSON.parse(localStorage.getItem(key));
        if (!server?.host || !["http:", "https:"].includes(server.protocol)) return false;
        const url = new URL(server.protocol + "//" + server.host + (server.port ? ":" + server.port : ""));
        return url.origin === location.origin;
      }).map(key => key.slice(7));
    } catch { return []; }
  }

  function isOvsProject() {
    return projects.get(currentProject())?.mode === "ovs";
  }

  async function get(path) {
    const response = await fetch(api + path, {cache: "no-store", signal: AbortSignal.timeout(10000)});
    if (!response.ok) throw new Error("HTTP " + response.status);
    return response.json();
  }

  function loadProjects() {
    if (lookup) return lookup;
    lookupError = "";
    lookup = get("/panel/projects").then(data => {
      if (!Array.isArray(data.projects)) throw new Error("Некорректный ответ каталога.");
      const entries = data.projects.filter(p => uuid.test(p.project_id) && Object.hasOwn(names, p.mode));
      projects = new Map(entries.map(p => [p.project_id.toLowerCase(), p]));
      loaded = true;
    }).catch(error => {
      lookupError = "Не удалось получить проекты контроллера. " + error.message;
    }).finally(() => {
      lookup = undefined;
      sync();
      if (dialog?.open) renderCatalog();
    });
    return lookup;
  }

  function openCatalog() {
    const url = new URL(location.href);
    if (!url.searchParams.has("labCatalog")) {
      url.searchParams.set("labCatalog", "1");
      history.pushState({...history.state, gooseCatalogEntry: true}, "", url);
    }
    sync();
  }

  function closeCatalog() {
    if (history.state?.gooseCatalogEntry) {
      history.back();
      return;
    }
    const url = new URL(location.href);
    url.searchParams.delete("labCatalog");
    history.replaceState(history.state, "", url);
    sync();
  }

  function renderCatalog() {
    catalogBody.replaceChildren();
    if (lookupError) catalogBody.append(node("p", lookupError));
    if (!loaded) {
      if (!lookupError) catalogBody.append(node("p", "Загружаем проекты…"));
      return;
    }
    const list = node("ul", undefined, "gp-app-projects");
    const selected = currentProject();
    const localServers = localServerIds();
    const routeServer = /\/server\/([^/]+)(?:\/|$)/.exec(location.pathname)?.[1];
    const server = localServers.includes(routeServer) ? routeServer : localServers[0];
    if (!server) {
      const init = node("a", "Открыть контроллер стенда в GNS3");
      init.href = webPath + "/bundled";
      catalogBody.append(node("p", "Откройте локальный контроллер в этом браузере для перехода к схемам."), init);
    }
    for (const [id, project] of [...projects].sort((a, b) => a[1].name.localeCompare(b[1].name, "ru"))) {
      const row = node("li");
      const link = node(server ? "a" : "strong", project.name);
      if (server) link.href = webPath + "/server/" + server + "/project/" + id;
      link.onclick = event => {
        if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey || !server) return;
        if (!window.dispatchEvent(new CustomEvent("goose-project-leave", {cancelable:true, detail:{href:link.href}}))) event.preventDefault();
      };
      if (selected === id) link.setAttribute("aria-current", "page");
      const detail = [names[project.mode], statuses[project.status] || project.status].filter(Boolean).join(" · ");
      row.append(link, node("span", detail));
      list.append(row);
    }
    catalogBody.append(list.children.length ? list : node("p", "На контроллере пока нет проектов."));
  }

  function showCatalog() {
    if (dialog?.open) return;
    dialog = node("dialog", undefined, "gp-app-catalog");
    dialog.setAttribute("aria-labelledby", "gp-app-catalog-title");
    const header = node("header");
    const title = node("h2", "Проекты контроллера стенда");
    title.id = "gp-app-catalog-title";
    header.append(title, button("Закрыть", closeCatalog));
    catalogBody = node("div");
    dialog.append(header, catalogBody, button("Обновить список", () => loadProjects()));
    dialog.oncancel = event => { event.preventDefault(); closeCatalog(); };
    document.body.append(dialog);
    dialog.showModal();
    renderCatalog();
    loadProjects();
  }

  async function inventory(id, target) {
    target.replaceChildren(node("p", "Получаем элементы схемы…"));
    let data;
    try {
      data = await get("/panel/" + id + "/topology");
      if (!Array.isArray(data.nodes) || !Array.isArray(data.links)) throw new Error("Некорректная топология.");
    } catch (error) {
      if (target.isConnected) target.replaceChildren(node("p", "Не удалось прочитать схему. " + error.message),
        button("Повторить", () => inventory(id, target)));
      return;
    }
    if (!target.isConnected) return;
    const devices = new Map(data.nodes.map(item => [item.node_id, item.name]));
    const labelPort = port => (devices.get(port.node_id) || port.node_id) + " · " +
      (port.label?.text || ("адаптер " + port.adapter_number + ", порт " + port.port_number));
    const links = data.links.map(item => ({item, name: (item.nodes || []).map(labelPort).join(" ↔ ") || item.link_id}));
    const options = [...data.nodes.map(item => ({item, name: item.name})), ...links];
    target.replaceChildren(node("h1", "Элементы схемы"), node("p",
      "Узлов " + data.nodes.length + " · Связей " + data.links.length));
    const project = projects.get(id);
    if (project?.mode === "generic" && project.can_activate === true && !data.nodes.length && !data.links.length) {
      const notice = node("p");
      notice.setAttribute("role", "status");
      const create = button("Добавить управляемый OVS", async () => {
        create.disabled = true;
        notice.textContent = "Создаём коммутатор…";
        try {
          const response = await fetch(api + "/panel/" + id + "/activate", {method: "POST",
            headers: {"Content-Type": "application/json"}, body: "{}", signal: AbortSignal.timeout(70000)});
          if (!response.ok) {
            const result = await response.json().catch(() => ({}));
            throw new Error(result.error || ("HTTP " + response.status));
          }
          await loadProjects();
          if (currentProject() !== id) return;
          if (!isOvsProject()) throw new Error("Не удалось подтвердить профиль OVS.");
          switchPage("topology");
        } catch (error) {
          if (!target.isConnected) return;
          notice.textContent = error.message;
          const refresh = button("Проверить состояние проекта", async () => {
            await loadProjects();
            if (currentProject() === id && target.isConnected) inventory(id, target);
          });
          create.replaceWith(refresh);
        }
      });
      target.append(create, notice);
    }
    if (!options.length) return;
    const label = node("label", "Элемент схемы ");
    const select = node("select");
    for (const [index, entry] of options.entries()) select.add(new Option(entry.name, String(index)));
    label.append(select);
    const details = node("dl");
    const raw = node("details");
    const pre = node("pre");
    raw.append(node("summary", "Параметры GNS3"), pre);
    target.append(label, details, raw);
    function show() {
      const {item, name} = options[select.selectedIndex];
      const rows = item.node_id
        ? [["Имя", name], ["Тип", item.node_type], ["Состояние", statuses[item.status] || item.status],
          ["UUID", item.node_id], ["Порты", item.ports?.map(port => port.name || port.short_name).filter(Boolean).join(", ")]]
        : [["Связь", name], ["Тип", item.link_type], ["UUID", item.link_id],
          ["Передача", typeof item.suspend === "boolean" ? (item.suspend ? "Приостановлена" : "Разрешена") : null]];
      details.replaceChildren();
      for (const [key, value] of rows) if (value) details.append(node("dt", key), node("dd", value));
      pre.textContent = JSON.stringify(item, null, 2);
    }
    select.onchange = show;
    show();
  }

  function switchPage(page) {
    const url = new URL(location.href);
    if (page === "topology") url.searchParams.delete("lab");
    else url.searchParams.set("lab", page);
    if (location.href !== url.href) history.pushState(history.state, "", url);
    sync();
  }

  const nativeToolbar = new MutationObserver(placeLauncher);
  function placeLauncher() {
    const toolbar = document.querySelector("app-projects .default-header .row, app-server-list .buttons-bar, #project-titlebar .project-titlebar-controls");
    if (!toolbar) return;
    nativeToolbar.disconnect();
    shell.classList.add("gp-app-docked");
    toolbar.append(shell);
  }

  function showShell(project, page) {
    nativeToolbar.disconnect();
    shell?.remove();
    shell = node("section", undefined, "gp-app-shell");
    const catalog = button("GOOSE Lab", openCatalog);
    catalog.setAttribute("aria-label", "GOOSE Lab — проекты контроллера стенда");
    shell.append(catalog);
    if (project?.mode === "ovs" || !project) {
      shell.classList.add("gp-app-launch");
      document.body.append(shell);
      nativeToolbar.observe(document.body, {subtree: true, childList: true});
      placeLauncher();
      return;
    } else {
      const nav = node("nav");
      nav.setAttribute("aria-label", "Разделы GOOSE Lab");
      nav.append(catalog, node("span", project.name, "gp-app-project-name"));
      const pages = [["topology", "Схема"], ["inventory", "Элементы схемы"]];
      if (["hsr", "prp"].includes(project.mode)) {
        pages.push(["tests", "Сценарии и испытания"], ["analysis", "Результаты"]);
      }
      if (!pages.some(([key]) => key === page)) page = "topology";
      for (const [key, title] of pages) {
        const control = button(title, () => switchPage(key));
        if (key === page) control.setAttribute("aria-current", "page");
        nav.append(control);
      }
      shell.append(nav);
      if (page !== "topology") {
        const main = node("div", undefined, "gp-app-page");
        shell.classList.add("gp-app-expanded");
        shell.append(main);
        document.body.append(shell);
        if (page === "inventory") inventory(project.project_id, main);
        else {
          const frame = node("iframe");
          frame.title = (page === "tests" ? "Испытания " : "Результаты ") + names[project.mode];
          frame.src = api + "/redundancy/" + project.mode + "/" + project.project_id + "/" +
            (page === "analysis" ? (project.mode === "hsr" ? "#metrics-title" : "#history-title") : "");
          main.classList.add("gp-app-embedded");
          main.append(frame);
        }
        return;
      }
    }
    document.body.append(shell);
  }

  let lastProject;
  function sync() {
    const id = currentProject();
    const url = new URL(location.href);
    if (url.searchParams.has("labCatalog")) showCatalog();
    else if (dialog?.open) { dialog.close(); dialog.remove(); dialog = undefined; }
    const project = projects.get(id);
    const key = location.pathname + "|" + url.searchParams.get("lab") + "|" + (project?.mode || "");
    if (key !== currentUrl) {
      currentUrl = key;
      document.body.classList.toggle("gp-native-gns3", !isOvsProject());
      showShell(project, url.searchParams.get("lab") || "topology");
    }
    if (lastProject !== id) {
      lastProject = id;
      if (id && (!loaded || !projects.has(id))) loadProjects();
    }
  }

  window.gooseLabApplication = {isOvsProject, openCatalog};
  window.addEventListener("popstate", sync);
  window.navigation?.addEventListener("currententrychange", () => queueMicrotask(sync));
  // GNS3 also navigates with Angular pushState in browsers without the Navigation API.
  if (!window.navigation) window.setInterval(sync, 500);
  sync();
})();
