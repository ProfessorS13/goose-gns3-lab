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
  let catalogQuery = "", catalogFilter = "all", catalogBusy = false, catalogMessage = "";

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
    const project=projects.get(currentProject());
    const workerPage=["redundancy","redundancy-analysis"].includes(new URL(location.href).searchParams.get("lab"));
    return project?.mode==="ovs" || (project?.scenario_runtime===true && !workerPage);
  }

  function workerMode() {
    const mode=projects.get(currentProject())?.mode;
    return ["prp","hsr"].includes(mode) ? mode.toUpperCase() : "";
  }

  async function get(path) {
    const response = await fetch(api + path, {cache: "no-store", signal: AbortSignal.timeout(10000)});
    if (!response.ok) throw new Error((await response.json().catch(() => ({}))).error || ("HTTP " + response.status));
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
    if (catalogBusy) return;
    if (history.state?.gooseCatalogEntry) {
      history.back();
      return;
    }
    const url = new URL(location.href);
    url.searchParams.delete("labCatalog");
    history.replaceState(history.state, "", url);
    sync();
  }

  async function postCatalog(path, body) {
    const response = await fetch(api + "/panel/projects/" + path, {method: "POST", cache: "no-store",
      headers: {"Content-Type": "application/json"}, body: JSON.stringify(body), signal: AbortSignal.timeout(120000)});
    const result = await response.json();
    if (!response.ok) throw new Error(result.error || ("HTTP " + response.status));
    return result;
  }

  function confirmCatalogAction(title, message, lock, expectedName) {
    return new Promise(resolve => {
      let typed;
      const popup = window.GooseUI.ConfirmDialog({title, message, lock,
        onConfirm: () => resolve(expectedName === undefined ? {} : {name:typed.value}),
        onCancel: () => resolve(null)});
      if (expectedName === undefined) return;
      const label = node("label", "Введите точное имя проекта для удаления");
      typed = node("input");
      typed.autocomplete = "off";
      typed.spellcheck = false;
      label.append(typed);
      popup.querySelector("footer").before(label);
      const confirm = popup.querySelector(".gu-primary");
      confirm.disabled = true;
      typed.oninput = () => { confirm.disabled = !(lock?.status_known && lock.blocked === false && typed.value === expectedName); };
      typed.focus();
    });
  }

  async function withCatalogConfirmation(title, message, expectedName, task) {
    if (catalogBusy) return;
    catalogBusy = true;
    catalogMessage = "";
    renderCatalog();
    try {
      const lock = await get("/panel/projects/lock").catch(error => {
        throw new Error("Не удалось проверить measurement.lock. " + error.message);
      });
      const body = await confirmCatalogAction(title, message, lock, expectedName);
      if (body !== null) {
        catalogMessage = await task(body);
        await loadProjects();
      }
    } catch (error) {
      catalogMessage = error.message;
    } finally {
      catalogBusy = false;
      if (dialog?.open) renderCatalog();
    }
  }

  function actOnProject(project, action) {
    const title = {open:"Открыть проект", close:"Закрыть проект", delete:"Удалить проект"}[action];
    const message = {open:"Открыть на контроллере", close:"Закрыть проект и его узлы", delete:"Удалить с контроллера"}[action];
    return withCatalogConfirmation(title, message + " «" + project.name + "»?", action === "delete" ? project.name : undefined,
      async body => {
        const leavesProject = action !== "open" && currentProject() === project.project_id;
        // The workspace owns draft prompts. With no href a veto never navigates
        // or sends the mutation; the operator can retry after resolving the draft.
        if (leavesProject && !window.dispatchEvent(new CustomEvent("goose-project-leave", {cancelable:true}))) {
          return "Действие отменено. Завершите работу с черновиком перед выходом из проекта.";
        }
        const result = await postCatalog(project.project_id + "/" + action, body);
        const expected = {open:"opened", close:"closed", delete:"deleted"}[action];
        if (result.project_id !== project.project_id || result.status !== expected) {
          throw new Error("Контроллер не подтвердил действие. Обновите список проектов.");
        }
        if (leavesProject && currentProject() === project.project_id) {
          location.replace(webPath + "/bundled?labCatalog=1");
        }
        return "«" + project.name + "» — " + (action === "delete" ? "удалён" : statuses[expected].toLowerCase()) + ".";
      });
  }

  async function uploadProject(file, format, send, progress) {
    const maxBytes = 256 * 1024 * 1024, chunkBytes = 384 * 1024;
    if (!file.size || file.size > maxBytes) throw new Error("Выберите непустой файл размером до 256 МиБ.");
    const uploadId = crypto.randomUUID();
    for (let offset = 0; offset < file.size; ) {
      const bytes = new Uint8Array(await file.slice(offset, offset + chunkBytes).arrayBuffer());
      let binary = "";
      for (let i = 0; i < bytes.length; i += 8192) binary += String.fromCharCode(...bytes.subarray(i, i + 8192));
      const result = await send("import", {upload_id:uploadId, format, offset, total:file.size, data:btoa(binary)});
      offset += bytes.length;
      if (result.offset !== offset || result.complete !== (offset === file.size)) {
        throw new Error("Контроллер не подтвердил объём переданных данных.");
      }
      progress(Math.round(100 * offset / file.size));
      if (result.complete) {
        if (!uuid.test(result.project?.project_id) || result.project?.status !== "closed") {
          throw new Error("Контроллер не подтвердил импорт в закрытом состоянии.");
        }
        return "Импортирован закрытый проект «" + result.project.name + "».";
      }
    }
  }

  function matchesProject(project, query, filter) {
    const term = query.trim().toLocaleLowerCase("ru");
    return (filter === "all" || project.status === filter) &&
      [project.name, project.project_id, names[project.mode]].some(v => v.toLocaleLowerCase("ru").includes(term));
  }

  function dateCell(project, key) {
    const stamp = project[key] && new Date(project[key]);
    const cell = node("td", stamp && Number.isFinite(stamp.getTime()) ? stamp.toLocaleString("ru-RU") : "— нет данных");
    cell.title = stamp && Number.isFinite(stamp.getTime()) ? stamp.toISOString() : project.unavailable?.[key] || "Нет данных";
    return cell;
  }

  function renderCatalog() {
    catalogBody.replaceChildren();
    if (lookupError) catalogBody.append(node("p", lookupError));
    if (!loaded) {
      if (!lookupError) catalogBody.append(node("p", "Загружаем проекты…"));
      else catalogBody.append(button("Обновить", loadProjects));
      return;
    }
    const toolbar = node("div", undefined, "gp-catalog-tools");
    const search = node("input"), filter = node("select");
    search.type = "search"; search.placeholder = "Название, тип сети или UUID"; search.value = catalogQuery;
    search.setAttribute("aria-label", "Поиск проектов");
    filter.setAttribute("aria-label", "Статус проекта");
    for (const [value,text] of [["all","Все статусы"],["opened","Открытые"],["closed","Закрытые"]]) {
      const option = node("option", text); option.value = value; filter.append(option);
    }
    filter.value = catalogFilter;
    const refresh = button("Обновить", loadProjects);
    refresh.disabled = catalogBusy;
    const picker = node("input");
    picker.type = "file"; picker.hidden = true; picker.accept = ".json,.gns3,.zip,.gns3project,.gns3p";
    const upload = button("Импорт проекта", () => picker.click());
    upload.disabled = catalogBusy;
    picker.onchange = () => {
      const file = picker.files[0];
      if (!file) return;
      const format = /\.(json|gns3)$/i.test(file.name) ? "json" : "archive";
      void withCatalogConfirmation("Импорт проекта", "Импортировать «"+file.name+"» в закрытом состоянии?", undefined,
        () => uploadProject(file,format,postCatalog,percent => {
          catalogMessage = "Импорт · " + percent + "%";
          const message = catalogBody.querySelector("[role=status]");
          if (message) message.textContent=catalogMessage;
        }));
    };
    toolbar.append(search, filter, refresh, upload, picker);
    catalogBody.append(toolbar);
    const notice = node("p", catalogMessage, "gp-catalog-notice");
    notice.setAttribute("role","status");
    catalogBody.append(notice);
    const scroll = node("div", undefined, "gp-catalog-scroll");
    const table = node("table", undefined, "gp-app-projects");
    const head = node("thead"), headings = node("tr");
    for (const title of ["Название", "Тип сети", "Состояние", "Изменён", "Последнее испытание", "Действия"]) {
      const th = node("th",title); th.scope="col"; headings.append(th);
    }
    head.append(headings);
    const body = node("tbody");
    table.append(head,body); scroll.append(table);
    const selected = currentProject();
    const localServers = localServerIds();
    const routeServer = /\/server\/([^/]+)(?:\/|$)/.exec(location.pathname)?.[1];
    const server = localServers.includes(routeServer) ? routeServer : localServers[0];
    if (!server) {
      const init = node("a", "Открыть контроллер стенда в GNS3");
      init.href = webPath + "/bundled";
      catalogBody.append(node("p", "Откройте локальный контроллер в этом браузере для перехода к схемам."), init);
    }
    function renderRows() {
      body.replaceChildren();
      for (const project of projects.values()) {
        if (!matchesProject(project,catalogQuery,catalogFilter)) continue;
        const id = project.project_id, opened = project.status === "opened";
        const row = node("tr"), name = node("td");
        if (opened) row.className = "gp-catalog-active";
        const link = node(server && opened ? "a" : "strong", project.name);
        if (server && opened) link.href = webPath + "/server/" + server + "/project/" + id;
        if (server && opened) link.onclick = event => {
          if (event.ctrlKey || event.metaKey || event.shiftKey || event.altKey) return;
          if (!window.dispatchEvent(new CustomEvent("goose-project-leave", {cancelable:true, detail:{href:link.href}}))) event.preventDefault();
        };
        if (selected === id) link.setAttribute("aria-current", "page");
        link.title = id;
        name.append(link);
        const state = node("td");
        const badge = node("span", statuses[project.status] || project.status,"gp-catalog-status");
        badge.dataset.status=project.status;
        const activity = node("small","Узлы "+(project.running_nodes ?? "—")+" · Контейнеры "+(project.running_containers ?? "—"));
        activity.title = [project.unavailable?.running_nodes,project.unavailable?.running_containers].filter(Boolean).join(" ") || "GNS3 nodes / Docker ps";
        state.append(badge,activity);
        const actions = node("td"), buttons = node("div",undefined,"gp-catalog-actions");
        const toggle = button(opened?"Закрыть":"Открыть",() => actOnProject(project,opened?"close":"open"));
        toggle.disabled = catalogBusy || !["opened","closed"].includes(project.status);
        const more = node("select");
        more.setAttribute("aria-label","Действия для " + project.name);
        for (const [value,text] of [["","Ещё…"],["archive","Скачать архив"],["json","Скачать JSON"],["delete","Удалить…"]]) {
          const option=node("option",text); option.value=value; more.append(option);
        }
        more.disabled=catalogBusy;
        more.onchange=() => {
          const value=more.value; more.value="";
          if (value === "delete") return actOnProject(project,"delete");
          if (!["archive","json"].includes(value)) return;
          const href=node("a"); href.href=api+"/panel/projects/"+id+"/export?format="+value;
          href.download=""; document.body.append(href); href.click(); href.remove();
        };
        buttons.append(toggle,more); actions.append(buttons);
        row.append(name, node("td", names[project.mode]), state, dateCell(project,"modified_at"), dateCell(project,"last_run_at"),actions);
        body.append(row);
      }
      if (!body.children.length) {
        const row=node("tr"), cell=node("td", projects.size ? "Нет проектов с такими параметрами." : "На контроллере пока нет проектов.");
        cell.colSpan=6; row.append(cell); body.append(row);
      }
    }
    search.oninput=() => { catalogQuery=search.value; renderRows(); };
    filter.onchange=() => { catalogFilter=filter.value; renderRows(); };
    renderRows();
    catalogBody.append(scroll);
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
    dialog.append(header, catalogBody);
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
    if (isOvsProject() || !project) {
      shell.classList.add("gp-app-launch");
      document.body.append(shell);
      nativeToolbar.observe(document.body, {subtree: true, childList: true});
      placeLauncher();
      return;
    } else {
      const nav = node("nav");
      nav.setAttribute("aria-label", "Разделы GOOSE Lab");
      nav.append(catalog, node("span", project.name, "gp-app-project-name"));
      const pages = [["topology", "Схема и устройства"], ["inventory", "Элементы схемы"], ["tests","Сценарии и испытания"]];
      if (["hsr", "prp"].includes(project.mode)) {
        pages.push(["redundancy","Испытания "+workerMode()],["redundancy-analysis","Результаты "+workerMode()]);
      }
      if (!pages.some(([key]) => key === page)) page = "topology";
      for (const [key, title] of pages) {
        const control = button(title, () => switchPage(key));
        if (key === page) control.setAttribute("aria-current", "page");
        nav.append(control);
      }
      shell.append(nav);
      if(page==="topology" && !project.scenario_runtime) {
        const manual=button("Начать ручную запись",()=>{});
        manual.disabled=true;
        const reason="В проекте не настроен исполнитель GOOSE для записи устройств.";
        manual.title=reason;shell.append(manual,node("span",reason));
      }
      if (page !== "topology") {
        const main = node("div", undefined, "gp-app-page");
        shell.classList.add("gp-app-expanded");
        shell.append(main);
        document.body.append(shell);
        if (page === "inventory") inventory(project.project_id, main);
        else if(page==="tests") {
          const tabs=node("nav",undefined,"gp-experiment-nav"),form=node("section",undefined,"gl-live");
          const editor=button("Редактор сценариев",()=>draw(true)),launch=button("Подготовка и запуск",()=>draw(false));
          tabs.append(editor,launch);main.append(tabs,form);
          function draw(edit,stationary=false) {
            form.replaceChildren();
            editor.setAttribute("aria-current",edit?"page":"false");launch.setAttribute("aria-current",edit?"false":"page");
            if(!edit){
              const event=button("Событийный сценарий",()=>draw(false,false));
              const windowMode=button("Стационарное окно / серия уровней",()=>draw(false,true));
              event.setAttribute("aria-pressed",String(!stationary));windowMode.setAttribute("aria-pressed",String(stationary));
              form.append(event,windowMode);
            }
            const reason=stationary ? "Стационарный исполнитель и закреплённый ELF c05a041c… поддерживают только профили star и cascade. Для событийного сценария и ручной записи проекту нужен исполнитель GOOSE." :
              "Для работы со сценариями в этом проекте требуется настроенный исполнитель GOOSE.";
            const inactive=button(edit?"Сохранить":stationary?"Запустить окно":"Запустить сценарий",()=>{});
            inactive.disabled=true;form.append(node("p",reason),inactive);
          }
          draw(new URL(location.href).searchParams.get("labMode")==="edit");
        }
        else {
          const frame = node("iframe");
          frame.title = (page === "redundancy" ? "Испытания " : "Результаты ") + names[project.mode];
          frame.src = api + "/redundancy/" + project.mode + "/" + project.project_id + "/" +
            (page === "redundancy-analysis" ? (project.mode === "hsr" ? "#metrics-title" : "#history-title") : "");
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
    if(url.searchParams.get("labMode")==="manual") {
      url.searchParams.delete("labMode");url.searchParams.delete("lab");
      history.replaceState(history.state,"",url);
    }
    if (url.searchParams.has("labCatalog")) showCatalog();
    else if (dialog?.open) { dialog.close(); dialog.remove(); dialog = undefined; }
    const project = projects.get(id);
    const key = [location.pathname,url.searchParams.get("lab"),url.searchParams.get("labMode"),project?.mode,project?.scenario_runtime].join("|");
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

  window.gooseLabApplication = {isOvsProject, openCatalog, workerMode};
  window.addEventListener("popstate", sync);
  window.navigation?.addEventListener("currententrychange", () => queueMicrotask(sync));
  // GNS3 also navigates with Angular pushState in browsers without the Navigation API.
  if (!window.navigation) window.setInterval(sync, 500);
  sync();
})();
