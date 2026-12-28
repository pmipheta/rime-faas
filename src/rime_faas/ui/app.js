(function () {
  "use strict";

  var TERMINAL_STATUSES = { succeeded: true, failed: true, timed_out: true };
  var KNOWN_STATUSES = { queued: true, running: true, succeeded: true, failed: true, timed_out: true };
  var STORAGE_KEY = "rime.adminToken";
  var SVG_NS = "http://www.w3.org/2000/svg";
  var STATUS_LABELS = {
    queued: "Queued",
    running: "Running",
    succeeded: "Succeeded",
    failed: "Failed",
    timed_out: "Timed out"
  };
  var MODE_LABELS = {
    admin: "Admin mode",
    demo: "Read-only demo",
    public: "Public read-only",
    locked: "Sign-in required",
    loading: "Connecting"
  };
  var ACCESS_COPY = {
    admin: { title: "Admin mode", text: "Publishing, private invokes, payloads, results and logs are enabled." },
    demo: { title: "Read-only demo", text: "Admin writes are disabled. Run the public demo functions and watch containers appear, then disappear at zero." },
    public: { title: "Public read-only", text: "Browse functions and workers, invoke public functions and open public invocation logs. Admin sign-in unlocks private controls." },
    locked: { title: "Sign-in required", text: "This controller is not publicly readable. Sign in with an admin token to continue." },
    loading: { title: "Connecting to controller", text: "Reading system state." }
  };
  var ACCESS_ICONS = {
    admin: "i-check",
    demo: "i-zap",
    public: "i-play",
    locked: "i-lock",
    loading: "i-lock"
  };
  var INVOKE_EXAMPLES = {
    "cron-next": { expression: "0 9 * * MON-FRI", count: 3 },
    "markdown": {
      text: "# Rime\n\nUseful **serverless** functions on a durable runtime.\n\n- cron expressions\n- markdown rendering\n- short links\n\n[Source](https://github.com/pmipheta/rime-faas)"
    },
    "short-links": {
      action: "create",
      url: "https://github.com/pmipheta/rime-faas",
      alias: "rime-demo"
    },
    "site-health": {}
  };
  var DEFAULT_AUTH_NOTE = "Enter the admin bearer token. It stays in this tab only and is never written to the page source.";

  var rtf = new Intl.RelativeTimeFormat("en", { numeric: "auto" });
  var shortTime = new Intl.DateTimeFormat("en", { month: "short", day: "numeric", hour: "2-digit", minute: "2-digit", second: "2-digit" });
  var fullTime = new Intl.DateTimeFormat("en", { dateStyle: "medium", timeStyle: "medium" });

  var state = {
    token: "",
    system: null,
    auth: { admin: false, admin_enabled: true, public_read: false, read: false },
    overview: null,
    overviewTimer: null,
    overviewLoading: false,
    bootInFlight: false,
    eventsBound: false,
    functionQuery: "",
    invocationQuery: "",
    statusFilter: "",
    selectedFunction: "",
    eventDirty: false,
    lastInvocationId: "",
    signatures: { functions: "", composer: "", invocations: "", workers: "" },
    detailId: null,
    detailGeneration: 0,
    detailAbort: null,
    detailPollTimer: null,
    authBusy: false,
    invokeBusy: false,
    deployBusy: false
  };

  function byId(id) {
    return document.getElementById(id);
  }

  function clearNode(element) {
    while (element.firstChild) {
      element.removeChild(element.firstChild);
    }
  }

  function appendChildren(element, children) {
    if (children === null || children === undefined || children === false) {
      return;
    }
    var list = Array.isArray(children) ? children : [children];
    list.forEach(function (child) {
      if (child === null || child === undefined || child === false) {
        return;
      }
      element.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
    });
  }

  function node(tag, options, children) {
    var opts = options || {};
    var element = document.createElement(tag);
    if (opts.className) {
      element.className = opts.className;
    }
    if (opts.text !== undefined && opts.text !== null) {
      element.textContent = String(opts.text);
    }
    if (opts.attrs) {
      Object.keys(opts.attrs).forEach(function (key) {
        var value = opts.attrs[key];
        if (value !== null && value !== undefined && value !== false) {
          element.setAttribute(key, String(value));
        }
      });
    }
    if (opts.dataset) {
      Object.keys(opts.dataset).forEach(function (key) {
        element.dataset[key] = String(opts.dataset[key]);
      });
    }
    appendChildren(element, children);
    return element;
  }

  function svgIcon(symbolId, className) {
    var svg = document.createElementNS(SVG_NS, "svg");
    svg.setAttribute("class", className || "icon");
    svg.setAttribute("aria-hidden", "true");
    var use = document.createElementNS(SVG_NS, "use");
    use.setAttribute("href", "#" + symbolId);
    svg.appendChild(use);
    return svg;
  }

  function setText(id, text) {
    var element = byId(id);
    if (element) {
      element.textContent = String(text === null || text === undefined ? "" : text);
    }
  }

  function codeNode(text) {
    return node("code", { text: text });
  }

  function statusLabel(status) {
    if (STATUS_LABELS[status]) {
      return STATUS_LABELS[status];
    }
    if (!status) {
      return "Unknown";
    }
    return String(status).charAt(0).toUpperCase() + String(status).slice(1);
  }

  function statusChip(status) {
    var name = KNOWN_STATUSES[status] ? status : "neutral";
    return node("span", { className: "status-chip status-chip--" + name, text: statusLabel(status) });
  }

  function setStatusChip(element, status) {
    var name = KNOWN_STATUSES[status] ? status : "neutral";
    element.className = "status-chip status-chip--" + name;
    element.textContent = statusLabel(status);
  }

  function parseDate(value) {
    if (!value) {
      return null;
    }
    var date = new Date(value);
    return Number.isNaN(date.getTime()) ? null : date;
  }

  function absoluteTime(value) {
    var date = parseDate(value);
    if (!date) {
      return "—";
    }
    return (date.getFullYear() === new Date().getFullYear() ? shortTime : fullTime).format(date);
  }

  function fullTimeTitle(value) {
    var date = parseDate(value);
    return date ? fullTime.format(date) : "";
  }

  function relativeTime(value) {
    var date = parseDate(value);
    if (!date) {
      return "—";
    }
    var diff = date.getTime() - Date.now();
    var absolute = Math.abs(diff);
    if (absolute < 1000) {
      return "now";
    }
    if (absolute < 60000) {
      return rtf.format(Math.round(diff / 1000), "second");
    }
    if (absolute < 3600000) {
      return rtf.format(Math.round(diff / 60000), "minute");
    }
    if (absolute < 86400000) {
      return rtf.format(Math.round(diff / 3600000), "hour");
    }
    return rtf.format(Math.round(diff / 86400000), "day");
  }

  function trimNumber(value, digits) {
    var number = Number(value);
    if (!Number.isFinite(number)) {
      return "—";
    }
    return String(Number(number.toFixed(digits)));
  }

  function formatDurationMs(value) {
    if (value === null || value === undefined || value === "") {
      return "—";
    }
    var ms = Number(value);
    if (!Number.isFinite(ms)) {
      return "—";
    }
    if (ms < 1000) {
      return Math.round(ms) + " ms";
    }
    if (ms < 60000) {
      var seconds = ms / 1000;
      return trimNumber(seconds, seconds < 10 ? 2 : 1) + " s";
    }
    if (ms < 3600000) {
      return Math.floor(ms / 60000) + "m " + Math.round((ms % 60000) / 1000) + "s";
    }
    return Math.floor(ms / 3600000) + "h " + Math.round((ms % 3600000) / 60000) + "m";
  }

  function formatSeconds(value) {
    var seconds = Number(value);
    if (!Number.isFinite(seconds) || seconds <= 0) {
      return "—";
    }
    if (seconds >= 3600) {
      return trimNumber(seconds / 3600, 2) + "h";
    }
    if (seconds >= 60) {
      return trimNumber(seconds / 60, 2) + "m";
    }
    return trimNumber(seconds, 2) + "s";
  }

  function formatJson(value) {
    if (value === undefined) {
      return "—";
    }
    try {
      return JSON.stringify(value, null, 2);
    } catch (error) {
      return String(value);
    }
  }

  function shortId(id) {
    return id.length > 12 ? id.slice(0, 12) : id;
  }

  function delay(ms) {
    return new Promise(function (resolve) {
      window.setTimeout(resolve, ms);
    });
  }

  function prefersReducedMotion() {
    return window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
  }

  function showToast(message, tone) {
    var toast = byId("toast");
    byId("toast-text").textContent = message;
    toast.dataset.tone = tone || "info";
    toast.hidden = false;
    window.clearTimeout(showToast.timer);
    showToast.timer = window.setTimeout(function () {
      toast.hidden = true;
    }, 3600);
  }

  async function apiFetch(path, options) {
    var opts = options || {};
    var headers = new Headers(opts.headers || {});
    if (state.token && !opts.noAuth) {
      headers.set("Authorization", "Bearer " + state.token);
    }
    var response;
    try {
      response = await fetch(path, {
        method: opts.method || "GET",
        headers: headers,
        body: opts.body,
        cache: "no-store"
      });
    } catch (error) {
      var networkError = new Error("The controller could not be reached.");
      networkError.network = true;
      throw networkError;
    }
    var payload = null;
    var contentType = response.headers.get("content-type") || "";
    if (contentType.indexOf("application/json") !== -1) {
      try {
        payload = await response.json();
      } catch (error) {
        payload = null;
      }
    } else {
      payload = await response.text();
    }
    if (!response.ok) {
      var message = "Request failed (HTTP " + response.status + ").";
      if (payload && typeof payload === "object" && payload.detail) {
        message = typeof payload.detail === "string" ? payload.detail : JSON.stringify(payload.detail);
      }
      var apiError = new Error(message);
      apiError.status = response.status;
      apiError.code = payload && payload.code;
      apiError.payload = payload;
      throw apiError;
    }
    return payload;
  }

  function setConnection(ok, label) {
    var wrapper = byId("connection-state");
    wrapper.classList.toggle("is-offline", !ok);
    setText("connection-label", label);
    var dots = wrapper.querySelectorAll(".pulse-dot");
    for (var i = 0; i < dots.length; i += 1) {
      dots[i].classList.toggle("is-offline", !ok);
    }
  }

  function currentMode() {
    if (state.auth.admin) {
      return "admin";
    }
    if (!state.auth.read) {
      return "locked";
    }
    if (!state.auth.admin_enabled) {
      return "demo";
    }
    return "public";
  }

  function applySystem() {
    var version = state.system ? state.system.version : "—";
    setText("sidebar-version", version);
    setText("footer-version", version);
  }

  function applyChrome() {
    var mode = currentMode();
    var chip = byId("mode-chip");
    chip.dataset.mode = mode;
    chip.textContent = MODE_LABELS[mode] || "Connecting";

    var authButton = byId("auth-button");
    var authLabel = byId("auth-button-label");
    var authUse = authButton.querySelector("use");
    if (state.auth.admin_enabled) {
      authButton.hidden = false;
      authLabel.textContent = state.auth.admin ? "Sign out" : "Admin sign in";
      if (authUse) {
        authUse.setAttribute("href", state.auth.admin ? "#i-logout" : "#i-login");
      }
    } else {
      authButton.hidden = true;
    }

    var copy = ACCESS_COPY[mode] || ACCESS_COPY.loading;
    var strip = byId("access-strip");
    strip.dataset.mode = mode;
    setText("access-title", copy.title);
    setText("access-text", copy.text);
    var stripUse = byId("access-strip-icon").querySelector("use");
    if (stripUse) {
      stripUse.setAttribute("href", "#" + (ACCESS_ICONS[mode] || "i-lock"));
    }
    byId("demo-banner").hidden = mode !== "demo";
    byId("deploy").hidden = !state.auth.admin;
    byId("deploy-nav").hidden = !state.auth.admin;
    if (!state.auth.admin) {
      clearDeployError();
      var staleDeployResult = byId("deploy-result");
      staleDeployResult.hidden = true;
      staleDeployResult.textContent = "";
    }
    byId("app-content").hidden = !state.auth.read;
    var gate = byId("auth-gate");
    gate.hidden = state.auth.read;
    var gateError = byId("gate-error");
    var gateButton = byId("auth-gate-button");
    if (!state.auth.read) {
      if (!state.auth.admin_enabled) {
        gateButton.hidden = true;
        gateError.hidden = false;
        gateError.textContent = "Admin is disabled on this deployment and public read access is off. No sign-in is available.";
      } else {
        gateButton.hidden = false;
        gateError.hidden = true;
        gateError.textContent = "";
      }
    } else {
      gateError.hidden = true;
      gateError.textContent = "";
    }
  }

  async function syncAuth() {
    var data = await apiFetch("/v1/auth");
    state.auth = {
      admin: Boolean(data.admin),
      admin_enabled: data.admin_enabled !== false,
      public_read: Boolean(data.public_read),
      read: Boolean(data.read || data.admin)
    };
    if (state.token && !state.auth.admin) {
      state.token = "";
      try {
        sessionStorage.removeItem(STORAGE_KEY);
      } catch (error) {
        /* Storage can be unavailable in hardened browser profiles. */
      }
    }
    if (!state.auth.read) {
      state.overview = null;
      state.signatures = { functions: "", composer: "", invocations: "", workers: "" };
    }
    return state.auth;
  }

  async function afterAuthChange() {
    applyChrome();
    if (state.auth.read) {
      if (state.overview) {
        renderOverview();
      }
      await loadOverview();
      scheduleOverview(0);
    } else {
      window.clearTimeout(state.overviewTimer);
      state.overviewTimer = null;
      state.overview = null;
      state.signatures = { functions: "", composer: "", invocations: "", workers: "" };
      setText("function-count", "0");
      setText("workers-summary", "");
      clearNode(byId("functions-grid"));
      clearNode(byId("invocations-body"));
      clearNode(byId("workers-grid"));
    }
  }

  function scheduleOverview(delayMs) {
    window.clearTimeout(state.overviewTimer);
    state.overviewTimer = window.setTimeout(async function () {
      if (!document.hidden && state.auth.read) {
        await loadOverview();
      }
      scheduleOverview(2000);
    }, typeof delayMs === "number" ? delayMs : 2000);
  }

  async function loadOverview() {
    if (!state.auth.read || state.overviewLoading) {
      return;
    }
    state.overviewLoading = true;
    try {
      var data = await apiFetch("/v1/overview");
      state.overview = data;
      setConnection(true, "Live");
      renderOverview();
    } catch (error) {
      if (error && (error.status === 401 || error.status === 403)) {
        await syncAuth();
        applyChrome();
        if (state.auth.read) {
          showToast("Your session changed. Showing the view your token allows.", "error");
          window.setTimeout(function () {
            if (state.auth.read) {
              loadOverview();
            }
          }, 60);
        } else {
          showToast("Admin sign-in is required to view this controller.", "error");
        }
      } else {
        setConnection(false, "Reconnecting");
      }
    } finally {
      state.overviewLoading = false;
    }
  }

  function emptyState(iconName, title, body) {
    var wrapper = node("div", { className: "empty-state" });
    wrapper.appendChild(node("span", { className: "empty-icon" }, svgIcon(iconName)));
    wrapper.appendChild(node("h3", { text: title }));
    wrapper.appendChild(node("p", {}, body));
    return wrapper;
  }

  function renderOverview() {
    if (!state.overview) {
      return;
    }
    renderStats();
    renderFunctions();
    renderComposerOptions();
    renderInvocations();
    renderWorkers();
  }

  function renderStats() {
    var stats = state.overview.stats;
    setText("stat-functions", stats.functions);
    setText("stat-functions-foot", stats.total_invocations + " invocations recorded");
    setText("stat-queued", stats.queued);
    setText("stat-queued-foot", "waiting for a worker");
    setText("stat-running", stats.running);
    setText("stat-running-foot", "leased right now");
    setText("stat-replicas", stats.warm_replicas);
    setText("stat-replicas-foot", stats.online_workers + " online · " + stats.total_workers + " registered");
    setText("stat-cold", stats.cold_starts);
    setText("stat-cold-foot", "warm starts " + stats.warm_starts);
    setText("stat-p95", stats.p95_ms === null || stats.p95_ms === undefined ? "—" : formatDurationMs(stats.p95_ms));
    setText("stat-p95-foot", stats.p50_ms === null || stats.p50_ms === undefined ? "finished invocations" : "p50 " + formatDurationMs(stats.p50_ms));
  }

  function runtimeBadge(runtime) {
    var isPython = runtime === "python";
    var badge = node("span", { className: "runtime-badge runtime-badge--" + (isPython ? "python" : "image"), text: isPython ? "python" : "image" });
    badge.insertBefore(svgIcon(isPython ? "i-function" : "i-image"), badge.firstChild);
    return badge;
  }

  function buildFunctionCard(fn) {
    var version = fn.current_version;
    var card = node("article", { className: "function-card" });
    var head = node("div", { className: "fn-head" });
    var name = node("h3", { className: "fn-name" });
    name.appendChild(document.createTextNode(fn.name));
    name.appendChild(node("span", { className: "fn-version", text: "v" + version.version }));
    head.appendChild(name);
    head.appendChild(runtimeBadge(version.runtime));
    card.appendChild(head);

    var badges = node("div", { className: "fn-badges" });
    badges.appendChild(node("span", {
      className: "mini-badge " + (version.public_invoke ? "mini-badge--public" : ""),
      text: version.public_invoke ? "Public invoke" : "Admin invoke"
    }));
    if (version.stateful) {
      badges.appendChild(node("span", {
        className: "mini-badge mini-badge--state",
        text: "Stateful" + (version.state_domain ? " · " + version.state_domain : "")
      }));
    }
    if (version.gpu > 0) {
      badges.appendChild(node("span", { className: "mini-badge mini-badge--gpu", text: "GPU ×" + version.gpu }));
    }
    if (version.runtime === "image" && !version.image_digest_pinned) {
      badges.appendChild(node("span", { className: "mini-badge mini-badge--warn", text: "Mutable tag" }));
    }
    card.appendChild(badges);

    card.appendChild(node("p", {
      className: "fn-description",
      text: fn.description || "No description yet."
    }));

    var specs = node("div", { className: "fn-specs" });
    var specTexts = [
      "timeout " + formatSeconds(version.timeout_seconds),
      "idle " + formatSeconds(version.idle_ttl_seconds),
      version.memory_mb + " MB",
      trimNumber(version.cpu, 2) + " vCPU",
      "×" + version.max_concurrency + " concurrency",
      "sha " + String(version.sha256 || "").slice(0, 7),
      version.runtime === "image" ? (version.image_digest_pinned ? "digest pinned" : "tag") : "handler"
    ];
    specTexts.forEach(function (text) {
      specs.appendChild(node("span", { className: "spec-chip", text: text }));
    });
    card.appendChild(specs);

    var foot = node("div", { className: "fn-foot" });
    var replicas = node("div", { className: "fn-replicas" });
    replicas.appendChild(node("span", {
      className: "replica-dot " + (fn.replicas > 0 ? "replica-dot--warm" : "replica-dot--zero")
    }));
    replicas.appendChild(node("span", {
      text: fn.replicas + (fn.replicas === 1 ? " warm replica" : " warm replicas")
    }));
    var metaBits = [];
    if (fn.running > 0) {
      metaBits.push(fn.running + " running");
    }
    if (fn.queued > 0) {
      metaBits.push(fn.queued + " queued");
    }
    if (metaBits.length) {
      replicas.appendChild(node("span", { className: "fn-run-meta", text: metaBits.join(" · ") }));
    }
    foot.appendChild(replicas);

    if (state.auth.admin || version.public_invoke) {
      var button = node("button", {
        className: "btn btn-ghost btn-sm",
        attrs: { type: "button", "aria-label": "Invoke " + fn.name },
        dataset: { invokeFunction: fn.name }
      }, [svgIcon("i-play"), "Invoke"]);
      foot.appendChild(button);
    } else {
      foot.appendChild(node("span", { className: "fn-lock" }, [svgIcon("i-lock"), "Admin invoke"]));
    }
    card.appendChild(foot);
    return card;
  }

  function renderFunctions() {
    if (!state.overview) {
      return;
    }
    var functions = state.overview.functions || [];
    var query = state.functionQuery.trim().toLowerCase();
    var signature = JSON.stringify([state.auth.admin, query, functions]);
    if (signature === state.signatures.functions) {
      return;
    }
    state.signatures.functions = signature;
    var grid = byId("functions-grid");
    clearNode(grid);
    setText("function-count", functions.length);
    if (!functions.length) {
      if (state.auth.admin) {
        grid.appendChild(emptyState("i-function", "No functions yet", [
          "Deploy one from the CLI: ",
          codeNode("rime deploy hello --code handler.py"),
          " or use the API docs."
        ]));
      } else {
        grid.appendChild(emptyState("i-function", "No functions yet", "This controller has no functions deployed. Check back after the operator publishes one."));
      }
      return;
    }
    var filtered = functions.filter(function (fn) {
      return !query || fn.name.toLowerCase().indexOf(query) !== -1;
    });
    if (!filtered.length) {
      grid.appendChild(emptyState("i-search", "No functions match", "Try a different name, or clear the filter."));
      return;
    }
    filtered.forEach(function (fn, index) {
      var card = buildFunctionCard(fn);
      card.style.animationDelay = Math.min(index * 35, 280) + "ms";
      grid.appendChild(card);
    });
  }

  function renderComposerOptions() {
    if (!state.overview) {
      return;
    }
    var functions = state.overview.functions || [];
    var allowed = functions.filter(function (fn) {
      return state.auth.admin || fn.current_version.public_invoke;
    });
    var signature = JSON.stringify([
      state.auth.read,
      state.auth.admin,
      allowed.map(function (fn) { return [fn.name, fn.current_version.version, fn.current_version.runtime]; })
    ]);
    if (signature !== state.signatures.composer) {
      state.signatures.composer = signature;
      var select = byId("invoke-function");
      var previous = state.selectedFunction || select.value;
      clearNode(select);
      allowed.forEach(function (fn) {
        var option = node("option", { text: fn.name + " · v" + fn.current_version.version });
        option.value = fn.name;
        select.appendChild(option);
      });
      var keep = allowed.some(function (fn) { return fn.name === previous; });
      if (keep) {
        state.selectedFunction = previous;
      } else if (allowed.length) {
        state.selectedFunction = allowed[0].name;
      } else {
        state.selectedFunction = "";
      }
      select.value = state.selectedFunction;
      applyInvokeExample(state.selectedFunction);
      var hint = byId("composer-hint");
      if (!state.auth.read) {
        hint.textContent = "Sign in to invoke functions.";
      } else if (!allowed.length) {
        hint.textContent = state.auth.admin
          ? "No functions are deployed yet. Deploy one with the CLI or API."
          : "No public functions to invoke. Sign in as admin or ask the operator to publish one.";
      } else if (state.auth.admin) {
        hint.textContent = "Admin mode: every function is invokable. Sync waits briefly; async returns a durable invocation immediately.";
      } else {
        hint.textContent = "Public mode: only public functions can be invoked. Sign in as admin to run private functions.";
      }
    }
    updateInvokeControls();
  }

  function applyInvokeExample(name) {
    if (state.eventDirty) {
      return;
    }
    var example = INVOKE_EXAMPLES[name];
    var field = byId("invoke-event");
    if (!example || !field) {
      return;
    }
    field.value = JSON.stringify(example, null, 2);
  }

  function updateInvokeControls() {
    var select = byId("invoke-function");
    byId("invoke-submit").disabled = state.invokeBusy || !state.auth.read || select.options.length === 0;
    setText("invoke-button-label", state.invokeBusy ? "Invoking…" : "Invoke function");
    byId("invoke-form").setAttribute("aria-busy", state.invokeBusy ? "true" : "false");
    byId("invoke-function").disabled = state.invokeBusy || select.options.length === 0;
  }

  function buildInvocationRow(item) {
    var row = node("tr", { attrs: { "data-invocation-id": item.id } });
    var statusCell = node("td");
    statusCell.appendChild(statusChip(item.status));
    row.appendChild(statusCell);

    var functionCell = node("td", { className: "fn-cell" });
    functionCell.appendChild(document.createTextNode(item.function));
    functionCell.appendChild(node("span", { className: "version-note", text: "v" + item.version }));
    row.appendChild(functionCell);

    var idCell = node("td");
    var idWrap = node("span", { className: "id-cell" });
    idWrap.setAttribute("title", item.id);
    idWrap.appendChild(node("span", { text: shortId(item.id) }));
    if (!state.auth.admin && !item.public_invoke) {
      var lock = svgIcon("i-lock");
      lock.setAttribute("aria-label", "Admin access required for details");
      idWrap.appendChild(lock);
    }
    idCell.appendChild(idWrap);
    row.appendChild(idCell);

    row.appendChild(node("td", {
      className: "metric-cell",
      text: item.total_ms === null || item.total_ms === undefined ? "—" : formatDurationMs(item.total_ms)
    }));

    var startValue = item.started_at || item.queued_at || item.created_at;
    var startCell = node("td", { className: "time-cell", text: relativeTime(startValue) });
    var startTitle = fullTimeTitle(startValue);
    if (startTitle) {
      startCell.title = startTitle;
    }
    row.appendChild(startCell);

    var attemptCell = node("td", { className: "attempt-cell" });
    attemptCell.appendChild(node("span", { text: item.attempts > 0 ? "×" + item.attempts : "—" }));
    if (item.cold_start === true) {
      attemptCell.appendChild(node("span", { className: "cold-chip cold-chip--cold", text: "cold" }));
    } else if (item.cold_start === false) {
      attemptCell.appendChild(node("span", { className: "cold-chip cold-chip--warm", text: "warm" }));
    }
    row.appendChild(attemptCell);

    var actionCell = node("td");
    var inspect = node("button", {
      className: "btn-inspect",
      attrs: { type: "button", "aria-label": "Inspect invocation " + item.id },
      dataset: { inspectId: item.id }
    }, ["Inspect", svgIcon("i-arrow-right")]);
    actionCell.appendChild(inspect);
    row.appendChild(actionCell);
    return row;
  }

  function renderInvocations() {
    if (!state.overview) {
      return;
    }
    var stats = state.overview.stats;
    var terminalCount = stats.succeeded + stats.failed + stats.timed_out;
    var badge = byId("success-rate");
    if (!terminalCount) {
      badge.textContent = "No completed runs yet";
    } else {
      badge.textContent = "Success " + Math.round(stats.success_rate * 100) + "% · " + terminalCount + " finished";
    }

    var items = state.overview.invocations || [];
    var signature = JSON.stringify([state.auth.admin, state.invocationQuery, state.statusFilter, items]);
    if (signature === state.signatures.invocations) {
      return;
    }
    state.signatures.invocations = signature;
    var tbody = byId("invocations-body");
    var active = document.activeElement;
    var focusId = active && active.dataset ? active.dataset.inspectId || null : null;
    clearNode(tbody);

    var query = state.invocationQuery.trim().toLowerCase();
    var filtered = items.filter(function (item) {
      if (state.statusFilter && item.status !== state.statusFilter) {
        return false;
      }
      if (!query) {
        return true;
      }
      return item.function.toLowerCase().indexOf(query) !== -1 || item.id.toLowerCase().indexOf(query) !== -1;
    });

    if (!filtered.length) {
      var emptyRow = node("tr", { className: "table-empty" });
      var emptyCell = node("td");
      emptyCell.colSpan = 7;
      if (!items.length) {
        emptyCell.appendChild(node("strong", { text: "No invocations yet" }));
        emptyCell.appendChild(node("span", { text: "Invoke a function from the composer to create the first row." }));
      } else {
        emptyCell.appendChild(node("strong", { text: "No invocations match these filters" }));
        emptyCell.appendChild(node("span", { text: "Clear the search or choose a different status." }));
      }
      emptyRow.appendChild(emptyCell);
      tbody.appendChild(emptyRow);
      return;
    }

    filtered.forEach(function (item) {
      tbody.appendChild(buildInvocationRow(item));
    });

    if (focusId) {
      var buttons = tbody.querySelectorAll("[data-inspect-id]");
      for (var i = 0; i < buttons.length; i += 1) {
        if (buttons[i].dataset.inspectId === focusId) {
          buttons[i].focus({ preventScroll: true });
          break;
        }
      }
    }
  }

  function buildWorkerCard(worker) {
    var card = node("article", { className: "worker-card" + (worker.online ? "" : " is-offline") });
    var head = node("div", { className: "worker-head" });
    var title = node("div");
    title.appendChild(node("h3", { className: "worker-name", text: worker.name || worker.id }));
    title.appendChild(node("p", { className: "worker-id", text: worker.id }));
    head.appendChild(title);
    var stateEl = node("span", { className: "worker-state" + (worker.online ? "" : " is-offline") });
    stateEl.appendChild(node("span", { className: "pulse-dot" }));
    stateEl.appendChild(document.createTextNode(worker.online ? "Online" : "Offline"));
    head.appendChild(stateEl);
    card.appendChild(head);

    var meta = node("div", { className: "worker-meta" });
    [
      ["Runtime", worker.runtime],
      ["Slots", worker.max_slots],
      ["GPU", worker.gpu_count],
      ["State domain", worker.state_domain || "any"],
      ["Last heartbeat", relativeTime(worker.last_heartbeat_at)],
      ["Registered", absoluteTime(worker.registered_at)]
    ].forEach(function (pair) {
      var item = node("div");
      item.appendChild(node("p", { className: "meta-label", text: pair[0] }));
      item.appendChild(node("p", { className: "meta-value", text: String(pair[1]) }));
      meta.appendChild(item);
    });
    card.appendChild(meta);

    var instances = Array.isArray(worker.instances) ? worker.instances : [];
    var count = instances.length;
    var slotLine = node("div", { className: "slot-line" });
    var track = node("div", { className: "slot-track" });
    var fill = node("div", { className: "slot-fill" });
    fill.style.width = Math.min(100, Math.round((count / Math.max(worker.max_slots, 1)) * 100)) + "%";
    track.appendChild(fill);
    slotLine.appendChild(track);
    slotLine.appendChild(node("span", { className: "slot-text", text: count + " / " + worker.max_slots + " slots" }));
    card.appendChild(slotLine);

    var instancesWrap = node("div", { className: "worker-instances" });
    instancesWrap.appendChild(node("p", { className: "worker-instances-label", text: "Warm containers" }));
    if (!count) {
      instancesWrap.appendChild(node("p", { className: "worker-none", text: "None. This worker is at zero." }));
    } else {
      var list = node("div", { className: "instance-list" });
      instances.forEach(function (instance) {
        var name = instance.function || "function";
        var version = instance.version !== undefined && instance.version !== null ? " v" + instance.version : "";
        var stateName = instance.state || "idle";
        var chip = node("span", {
          className: "instance-chip" + (stateName === "busy" ? " instance-chip--busy" : ""),
          attrs: { title: name + version + " is " + stateName }
        });
        chip.appendChild(node("span", { className: "instance-dot" }));
        chip.appendChild(document.createTextNode(name + version + " · " + stateName));
        list.appendChild(chip);
      });
      instancesWrap.appendChild(list);
    }
    card.appendChild(instancesWrap);
    return card;
  }

  function renderWorkers() {
    if (!state.overview) {
      return;
    }
    var workers = state.overview.workers || [];
    var signature = JSON.stringify(workers);
    if (signature === state.signatures.workers) {
      return;
    }
    state.signatures.workers = signature;
    var grid = byId("workers-grid");
    clearNode(grid);
    var online = workers.filter(function (worker) { return worker.online; }).length;
    setText("workers-summary", workers.length ? online + " of " + workers.length + " online" : "");
    if (!workers.length) {
      grid.appendChild(emptyState("i-workers", "No workers registered", [
        "Start a worker with ",
        codeNode("rime-worker"),
        " and it will register here. Warm containers are reported on every heartbeat."
      ]));
      return;
    }
    workers.forEach(function (worker) {
      var card = buildWorkerCard(worker);
      grid.appendChild(card);
    });
  }

  function chooseFunction(name) {
    state.selectedFunction = name;
    var select = byId("invoke-function");
    if (select) {
      var exists = false;
      for (var i = 0; i < select.options.length; i += 1) {
        if (select.options[i].value === name) {
          exists = true;
          break;
        }
      }
      if (exists) {
        select.value = name;
      }
    }
    applyInvokeExample(name);
    clearInvokeError();
    if (window.matchMedia && window.matchMedia("(max-width: 1120px)").matches) {
      byId("invoke-card").scrollIntoView({ behavior: prefersReducedMotion() ? "auto" : "smooth", block: "start" });
    }
    window.setTimeout(function () {
      var eventInput = byId("invoke-event");
      if (eventInput) {
        eventInput.focus({ preventScroll: true });
      }
    }, 100);
  }

  function clearInvokeError() {
    var error = byId("invoke-error");
    error.hidden = true;
    error.textContent = "";
  }

  function showInvokeError(message) {
    var error = byId("invoke-error");
    error.textContent = message;
    error.hidden = false;
  }

  function setInvokeBusy(busy) {
    state.invokeBusy = busy;
    updateInvokeControls();
  }

  async function submitInvoke(event) {
    event.preventDefault();
    if (state.invokeBusy) {
      return;
    }
    clearInvokeError();
    var functionName = byId("invoke-function").value;
    if (!functionName) {
      showInvokeError("Choose a function to invoke.");
      return;
    }
    var raw = byId("invoke-event").value;
    var payload;
    try {
      payload = JSON.parse(raw || "{}");
    } catch (error) {
      showInvokeError("Event must be valid JSON: " + error.message);
      byId("invoke-event").focus();
      return;
    }
    var asyncMode = byId("invoke-mode-async").checked;
    var headers = { "Content-Type": "application/json" };
    if (asyncMode) {
      headers["X-Rime-Async"] = "true";
    }
    if (state.token) {
      headers.Authorization = "Bearer " + state.token;
    }
    setInvokeBusy(true);
    byId("invoke-result").hidden = true;
    try {
      var response = await fetch("/v1/functions/" + encodeURIComponent(functionName) + "/invoke", {
        method: "POST",
        headers: headers,
        body: JSON.stringify(payload),
        cache: "no-store"
      });
      var data = null;
      try {
        data = await response.json();
      } catch (error) {
        data = null;
      }
      if (!response.ok) {
        var message = "Invoke failed (HTTP " + response.status + ").";
        if (response.status === 429) {
          message = "Public invoke limit reached. Wait a moment and try again.";
        } else if (response.status === 401) {
          message = "This function needs admin access. Sign in to invoke it.";
        } else if (data && data.detail) {
          message = typeof data.detail === "string" ? data.detail : "Request validation failed. Check the event JSON and function configuration.";
        }
        var failure = new Error(message);
        failure.status = response.status;
        throw failure;
      }
      if (!data || !data.id) {
        throw new Error("The controller returned an unexpected response.");
      }
      state.lastInvocationId = data.id;
      setStatusChip(byId("invoke-result-status"), data.status || "queued");
      setText("invoke-result-id", data.id);
      byId("invoke-result").hidden = false;
      openDetail(data.id);
      loadOverview();
    } catch (error) {
      showInvokeError(error.message || "The invoke request failed.");
    } finally {
      setInvokeBusy(false);
    }
  }

  function updateDeploySourceFields() {
    var source = byId("deploy-source").value;
    byId("deploy-code-field").hidden = source !== "python";
    byId("deploy-image-field").hidden = source !== "image";
  }

  function updateDeployStateFields() {
    byId("deploy-state-domain-field").hidden = !byId("deploy-stateful").checked;
  }

  function clearDeployError() {
    var error = byId("deploy-error");
    error.hidden = true;
    error.textContent = "";
  }

  function showDeployError(message) {
    var error = byId("deploy-error");
    error.textContent = message;
    error.hidden = false;
  }

  function setDeployBusy(busy) {
    state.deployBusy = busy;
    byId("deploy-submit").disabled = busy;
    setText("deploy-button-label", busy ? "Deploying…" : "Deploy function");
    byId("deploy-form").setAttribute("aria-busy", busy ? "true" : "false");
  }

  function deployNumber(id, min, max, integer, message) {
    var raw = byId(id).value.trim();
    var value = Number(raw);
    if (
      raw === "" ||
      !isFinite(value) ||
      value < min ||
      value > max ||
      (integer && Math.floor(value) !== value)
    ) {
      throw new Error(message);
    }
    return value;
  }

  function deployErrorMessage(error) {
    var payload = error && error.payload;
    if (payload && payload.detail) {
      if (typeof payload.detail === "string") {
        return payload.detail;
      }
      if (Array.isArray(payload.detail)) {
        return payload.detail
          .map(function (item) {
            if (item && typeof item.msg === "string") {
              return item.msg.replace(/^Value error, /, "");
            }
            return JSON.stringify(item);
          })
          .join(" · ");
      }
    }
    return error && error.message ? error.message : "Deploy failed.";
  }

  function resetDeployForm() {
    byId("deploy-form").reset();
    updateDeploySourceFields();
    updateDeployStateFields();
    clearDeployError();
    var result = byId("deploy-result");
    result.hidden = true;
    result.textContent = "";
    setDeployBusy(false);
    byId("deploy-name").focus();
  }

  async function submitDeploy(event) {
    event.preventDefault();
    if (state.deployBusy) {
      return;
    }
    clearDeployError();
    var result = byId("deploy-result");
    result.hidden = true;
    result.textContent = "";
    if (!state.auth.admin) {
      showDeployError("Sign in as admin to deploy a function.");
      return;
    }
    var name = byId("deploy-name").value.trim();
    if (!/^[a-z0-9](?:[a-z0-9-]{0,38}[a-z0-9])?$/.test(name)) {
      showDeployError(
        "Function name must be 1–40 lowercase letters, digits or hyphens, start and end with a letter or digit."
      );
      byId("deploy-name").focus();
      return;
    }
    var source = byId("deploy-source").value;
    var payload = {
      runtime: source === "image" ? "image" : "python",
      description: byId("deploy-description").value.trim(),
      env: {},
      public_invoke: byId("deploy-public").checked
    };
    try {
      payload.timeout_seconds = deployNumber(
        "deploy-timeout",
        1,
        86400,
        false,
        "Timeout must be between 1 and 86400 seconds."
      );
      payload.idle_ttl_seconds = deployNumber(
        "deploy-idle-ttl",
        1,
        86400,
        false,
        "Idle TTL must be between 1 and 86400 seconds."
      );
      payload.memory_mb = deployNumber(
        "deploy-memory",
        32,
        8192,
        true,
        "Memory must be a whole number between 32 and 8192 MB."
      );
      payload.cpu = deployNumber(
        "deploy-cpu",
        0.05,
        8,
        false,
        "CPU must be between 0.05 and 8 cores."
      );
    } catch (error) {
      showDeployError(error.message);
      return;
    }
    if (source === "image") {
      var image = byId("deploy-image").value.trim();
      if (!image) {
        showDeployError("Enter an OCI image reference.");
        byId("deploy-image").focus();
        return;
      }
      payload.image = image;
    } else {
      var code = byId("deploy-code").value;
      if (!code.trim()) {
        showDeployError("Paste the Python handler.py source before deploying.");
        byId("deploy-code").focus();
        return;
      }
      payload.code = code;
    }
    var stateful = byId("deploy-stateful").checked;
    payload.stateful = stateful;
    if (stateful) {
      var domain = byId("deploy-state-domain").value.trim();
      if (!domain) {
        showDeployError("State domain is required for a stateful function.");
        byId("deploy-state-domain").focus();
        return;
      }
      payload.state_domain = domain;
    }
    setDeployBusy(true);
    try {
      var data = await apiFetch("/v1/functions/" + encodeURIComponent(name), {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(payload)
      });
      var version =
        data && data.version && data.version.version !== undefined
          ? data.version.version
          : "?";
      var runtime =
        data && data.version && data.version.runtime ? data.version.runtime : payload.runtime;
      result.textContent =
        "Deployed " + name + " v" + version + " (" + runtime + "). Open Functions to invoke it.";
      result.hidden = false;
      showToast("Deployed " + name + " v" + version + ".");
      state.selectedFunction = name;
      await loadOverview();
    } catch (error) {
      if (error && error.status === 401) {
        showDeployError("Admin sign-in is required to deploy functions.");
      } else {
        showDeployError(deployErrorMessage(error));
      }
    } finally {
      setDeployBusy(false);
    }
  }

  function openAuthDialog(note) {
    var dialog = byId("auth-dialog");
    var input = byId("auth-token-input");
    var error = byId("auth-error");
    input.value = "";
    error.hidden = true;
    error.textContent = "";
    byId("auth-dialog-note").textContent = note || DEFAULT_AUTH_NOTE;
    if (!dialog.open) {
      dialog.showModal();
    }
    window.setTimeout(function () {
      input.focus();
    }, 0);
  }

  function closeAuthDialog() {
    var dialog = byId("auth-dialog");
    if (dialog.open) {
      dialog.close();
    }
    var error = byId("auth-error");
    error.hidden = true;
    error.textContent = "";
  }

  function showAuthError(message) {
    var error = byId("auth-error");
    error.textContent = message;
    error.hidden = false;
  }

  async function submitAuth(event) {
    event.preventDefault();
    if (state.authBusy) {
      return;
    }
    var input = byId("auth-token-input");
    var token = input.value.trim();
    if (!token) {
      showAuthError("Enter the admin token to continue.");
      input.focus();
      return;
    }
    state.authBusy = true;
    var submit = byId("auth-submit");
    var label = submit.querySelector("span");
    submit.disabled = true;
    if (label) {
      label.textContent = "Checking…";
    }
    var errorEl = byId("auth-error");
    errorEl.hidden = true;
    try {
      var response = await fetch("/v1/auth", {
        headers: { Authorization: "Bearer " + token },
        cache: "no-store"
      });
      var data = null;
      try {
        data = await response.json();
      } catch (error) {
        data = null;
      }
      if (!response.ok || !data) {
        showAuthError("Sign-in failed (HTTP " + response.status + "). Try again.");
        return;
      }
      if (data.admin !== true) {
        showAuthError("That token was not accepted. Check the controller's admin token.");
        return;
      }
      state.token = token;
      try {
        sessionStorage.setItem(STORAGE_KEY, token);
      } catch (error) {
        /* The token still works for this page load. */
      }
      state.auth = {
        admin: true,
        admin_enabled: data.admin_enabled !== false,
        public_read: Boolean(data.public_read),
        read: true
      };
      closeAuthDialog();
      showToast("Signed in as admin.");
      await afterAuthChange();
      if (byId("detail-dialog").open && state.detailId) {
        openDetail(state.detailId);
      }
    } catch (error) {
      showAuthError(error && error.message ? error.message : "Could not reach the controller. Try again.");
    } finally {
      state.authBusy = false;
      submit.disabled = false;
      if (label) {
        label.textContent = "Sign in";
      }
    }
  }

  async function signOut() {
    state.token = "";
    try {
      sessionStorage.removeItem(STORAGE_KEY);
    } catch (error) {
      /* Nothing to clear from storage. */
    }
    closeDetail();
    closeAuthDialog();
    try {
      await syncAuth();
    } catch (error) {
      state.auth = { admin: false, admin_enabled: true, public_read: false, read: false };
      showToast("Signed out locally. The controller could not be reached.", "error");
    }
    await afterAuthChange();
    showToast("Signed out. Read-only view restored.");
  }

  function detailIsCurrent(id, generation) {
    return state.detailId === id && state.detailGeneration === generation;
  }

  function abortDetailRequests() {
    if (state.detailAbort) {
      state.detailAbort.abort();
      state.detailAbort = null;
    }
    window.clearTimeout(state.detailPollTimer);
    state.detailPollTimer = null;
  }

  function cleanupDetail() {
    state.detailId = null;
    state.detailGeneration += 1;
    abortDetailRequests();
  }

  function closeDetail() {
    cleanupDetail();
    var dialog = byId("detail-dialog");
    if (dialog.open) {
      dialog.close();
    }
  }

  function clearDetailContent() {
    clearNode(byId("detail-meta"));
    setText("detail-payload", "");
    setText("detail-result", "");
    setText("detail-error", "");
    byId("detail-result-block").hidden = true;
    byId("detail-error-block").hidden = true;
    resetLogs();
  }

  function resetLogs() {
    var logs = byId("detail-logs");
    clearNode(logs);
    logs.appendChild(node("div", { className: "log-empty", text: "Waiting for logs…" }));
    setText("detail-logs-status", "Waiting");
    setText("detail-stream-note", "Live log stream. Lines stay with this invocation.");
  }

  function setDetailLogsStatus(text) {
    setText("detail-logs-status", text);
  }

  function appendLogLine(entry, id, generation) {
    if (!detailIsCurrent(id, generation)) {
      return;
    }
    var logView = byId("detail-logs");
    var empty = logView.querySelector(".log-empty");
    if (empty) {
      empty.remove();
    }
    var stream = entry.stream === "stderr" || entry.stream === "system" ? entry.stream : "stdout";
    var line = node("div", {
      className: "log-line log-line--" + stream,
      text: entry.line === undefined || entry.line === null ? "" : String(entry.line)
    });
    var stickToBottom = logView.scrollHeight - logView.scrollTop - logView.clientHeight < 48;
    logView.appendChild(line);
    while (logView.children.length > 2000) {
      logView.removeChild(logView.firstChild);
    }
    if (stickToBottom) {
      logView.scrollTop = logView.scrollHeight;
    }
  }

  function renderLogsList(items, id, generation) {
    if (!detailIsCurrent(id, generation)) {
      return;
    }
    var logView = byId("detail-logs");
    clearNode(logView);
    if (!items || !items.length) {
      logView.appendChild(node("div", { className: "log-empty", text: "No log output yet." }));
      return;
    }
    items.forEach(function (entry) {
      if (!detailIsCurrent(id, generation)) {
        return;
      }
      var stream = entry.stream === "stderr" || entry.stream === "system" ? entry.stream : "stdout";
      logView.appendChild(node("div", {
        className: "log-line log-line--" + stream,
        text: entry.line === undefined || entry.line === null ? "" : String(entry.line)
      }));
    });
    logView.scrollTop = logView.scrollHeight;
  }

  function showDetailError(error, id, generation, idPrefix) {
    if (!detailIsCurrent(id, generation)) {
      return;
    }
    abortDetailRequests();
    byId("detail-content").hidden = true;
    byId("detail-restricted").hidden = false;
    var title = byId("detail-restricted-title");
    var text = byId("detail-restricted-text");
    var action = byId("detail-restricted-action");
    action.hidden = true;
    action.onclick = null;
    setDetailLogsStatus("Unavailable");
    var status = error && error.status;
    if (status === 401 || status === 403) {
      if (state.auth.admin_enabled) {
        title.textContent = "Admin access required";
        text.textContent = "This invocation belongs to a non-public function. Sign in as an admin to see its payload, result and logs.";
        action.hidden = false;
        action.textContent = "Admin sign in";
        action.onclick = function () {
          openAuthDialog("Sign in to view this invocation's payload, result and logs.");
        };
      } else {
        title.textContent = "Details are restricted";
        text.textContent = "This invocation belongs to a non-public function. The read-only demo exposes details and logs only for public functions.";
      }
    } else if (status === 404) {
      title.textContent = "Invocation not found";
      text.textContent = "It may have been deleted together with its function.";
    } else {
      title.textContent = "Could not load invocation";
      text.textContent = error && error.message ? error.message : "The controller did not return this invocation.";
    }
  }

  function buildMetaItem(label, value) {
    return node("div", { className: "meta-item" }, [
      node("p", { className: "meta-label", text: label }),
      node("p", { className: "meta-value", text: value })
    ]);
  }

  function renderDetail(detail) {
    setText("detail-title", detail.function + " v" + detail.version);
    setText("detail-id", detail.id);
    setStatusChip(byId("detail-status-chip"), detail.status);
    byId("detail-restricted").hidden = true;
    byId("detail-content").hidden = false;
    var meta = byId("detail-meta");
    clearNode(meta);
    var cold = detail.cold_start === true ? "yes" : detail.cold_start === false ? "no" : "—";
    var startup = detail.startup_ms === null || detail.startup_ms === undefined ? "—" : formatDurationMs(detail.startup_ms);
    var run = detail.run_ms === null || detail.run_ms === undefined ? "—" : formatDurationMs(detail.run_ms);
    [
      ["Cold start", cold],
      ["Attempts", detail.attempts + " of " + detail.max_attempts],
      ["Queued", absoluteTime(detail.queued_at)],
      ["Started", absoluteTime(detail.started_at)],
      ["Finished", absoluteTime(detail.finished_at)],
      ["Total duration", detail.total_ms === null || detail.total_ms === undefined ? "—" : formatDurationMs(detail.total_ms)],
      ["Queue wait", detail.queue_ms === null || detail.queue_ms === undefined ? "—" : formatDurationMs(detail.queue_ms)],
      ["Startup / run", startup + " / " + run]
    ].forEach(function (pair) {
      meta.appendChild(buildMetaItem(pair[0], pair[1]));
    });
    setText("detail-payload", formatJson(detail.payload));
    var showResult = detail.status === "succeeded";
    byId("detail-result-block").hidden = !showResult;
    setText("detail-result", showResult ? formatJson(detail.result === undefined ? null : detail.result) : "");
    var hasError = typeof detail.error === "string" && detail.error.length > 0;
    byId("detail-error-block").hidden = !hasError;
    setText("detail-error", hasError ? detail.error : "");
  }

  async function refreshDetail(id, generation) {
    if (!detailIsCurrent(id, generation)) {
      return;
    }
    try {
      var detail = await apiFetch("/v1/invocations/" + encodeURIComponent(id));
      if (detailIsCurrent(id, generation)) {
        renderDetail(detail);
      }
    } catch (error) {
      /* The live stream already showed what it could. */
    }
  }

  function parseSseBlock(raw) {
    var eventName = "message";
    var dataLines = [];
    raw.split("\n").forEach(function (line) {
      if (line.indexOf("event:") === 0) {
        eventName = line.slice(6).trim();
      } else if (line.indexOf("data:") === 0) {
        dataLines.push(line.slice(5).trimStart());
      }
    });
    if (!dataLines.length) {
      return null;
    }
    try {
      return { eventName: eventName, data: JSON.parse(dataLines.join("\n")) };
    } catch (error) {
      return null;
    }
  }

  function handleStreamEvent(parsed, id, generation) {
    if (!parsed || !detailIsCurrent(id, generation)) {
      return;
    }
    if (parsed.eventName === "status") {
      var summary = parsed.data || {};
      setStatusChip(byId("detail-status-chip"), summary.status);
      if (summary.function) {
        setText("detail-title", summary.function + (summary.version !== undefined ? " v" + summary.version : ""));
      }
      if (TERMINAL_STATUSES[summary.status]) {
        setDetailLogsStatus("Complete");
      } else {
        setDetailLogsStatus("Live");
      }
    } else if (parsed.eventName === "log") {
      appendLogLine(parsed.data || {}, id, generation);
    } else if (parsed.eventName === "done") {
      var done = parsed.data || {};
      setStatusChip(byId("detail-status-chip"), done.status);
      setDetailLogsStatus("Complete");
      refreshDetail(id, generation);
    }
  }

  async function pollDetailAndLogs(id, generation) {
    if (!detailIsCurrent(id, generation)) {
      return;
    }
    try {
      var detail = await apiFetch("/v1/invocations/" + encodeURIComponent(id));
      if (!detailIsCurrent(id, generation)) {
        return;
      }
      renderDetail(detail);
      var logs = await apiFetch("/v1/invocations/" + encodeURIComponent(id) + "/logs");
      if (!detailIsCurrent(id, generation)) {
        return;
      }
      renderLogsList(logs.items || [], id, generation);
      if (TERMINAL_STATUSES[detail.status]) {
        setDetailLogsStatus("Complete");
      } else {
        setDetailLogsStatus("Polling");
        state.detailPollTimer = window.setTimeout(function () {
          pollDetailAndLogs(id, generation);
        }, 1000);
      }
    } catch (error) {
      if (!detailIsCurrent(id, generation)) {
        return;
      }
      if (error && (error.status === 401 || error.status === 403)) {
        showDetailError(error, id, generation);
        return;
      }
      setDetailLogsStatus("Reconnecting");
      state.detailPollTimer = window.setTimeout(function () {
        pollDetailAndLogs(id, generation);
      }, 1500);
    }
  }

  function scheduleDetailPoll(id, generation) {
    window.clearTimeout(state.detailPollTimer);
    state.detailPollTimer = window.setTimeout(function () {
      pollDetailAndLogs(id, generation);
    }, 800);
  }

  async function startInvocationStream(id, generation) {
    if (!detailIsCurrent(id, generation)) {
      return;
    }
    if (state.detailAbort) {
      state.detailAbort.abort();
    }
    var controller = new AbortController();
    state.detailAbort = controller;
    var headers = {};
    if (state.token) {
      headers.Authorization = "Bearer " + state.token;
    }
    try {
      var response = await fetch("/v1/invocations/" + encodeURIComponent(id) + "/stream", {
        headers: headers,
        signal: controller.signal,
        cache: "no-store"
      });
      if (!detailIsCurrent(id, generation)) {
        return;
      }
      if (response.status === 401 || response.status === 403) {
        showDetailError({ status: response.status }, id, generation);
        return;
      }
      if (!response.ok || !response.body) {
        throw new Error("Log stream failed (HTTP " + response.status + ").");
      }
      var reader = response.body.getReader();
      var decoder = new TextDecoder();
      var buffer = "";
      var streamDone = false;
      while (true) {
        var chunk = await reader.read();
        if (chunk.done) {
          break;
        }
        buffer += decoder.decode(chunk.value, { stream: true }).replace(/\r\n/g, "\n");
        var boundary = buffer.indexOf("\n\n");
        while (boundary !== -1) {
          var raw = buffer.slice(0, boundary);
          buffer = buffer.slice(boundary + 2);
          var parsed = parseSseBlock(raw);
          if (parsed) {
            if (parsed.eventName === "done") {
              streamDone = true;
            }
            handleStreamEvent(parsed, id, generation);
          }
          boundary = buffer.indexOf("\n\n");
        }
        if (!detailIsCurrent(id, generation)) {
          controller.abort();
          return;
        }
      }
      if (detailIsCurrent(id, generation) && !streamDone) {
        setDetailLogsStatus("Reconnecting");
        scheduleDetailPoll(id, generation);
      }
    } catch (error) {
      if (error && error.name === "AbortError") {
        return;
      }
      if (!detailIsCurrent(id, generation)) {
        return;
      }
      setDetailLogsStatus("Reconnecting");
      scheduleDetailPoll(id, generation);
    }
  }

  async function loadDetail(id, generation) {
    try {
      var detail = await apiFetch("/v1/invocations/" + encodeURIComponent(id));
      if (!detailIsCurrent(id, generation)) {
        return;
      }
      renderDetail(detail);
      if (TERMINAL_STATUSES[detail.status]) {
        setDetailLogsStatus("Complete");
      } else {
        setDetailLogsStatus("Live");
      }
      startInvocationStream(id, generation);
    } catch (error) {
      if (!detailIsCurrent(id, generation)) {
        return;
      }
      showDetailError(error, id, generation);
    }
  }

  function openDetail(id) {
    if (!id) {
      return;
    }
    abortDetailRequests();
    state.detailGeneration += 1;
    var generation = state.detailGeneration;
    state.detailId = id;
    var dialog = byId("detail-dialog");
    if (!dialog.open) {
      dialog.showModal();
    }
    var summary = null;
    if (state.overview) {
      (state.overview.invocations || []).some(function (item) {
        if (item.id === id) {
          summary = item;
          return true;
        }
        return false;
      });
    }
    setText("detail-title", summary ? summary.function + " v" + summary.version : "Invocation");
    setText("detail-id", id);
    setStatusChip(byId("detail-status-chip"), summary ? summary.status : "loading");
    byId("detail-restricted").hidden = true;
    byId("detail-content").hidden = true;
    clearDetailContent();
    loadDetail(id, generation);
  }

  async function copyInvocationId() {
    if (!state.detailId) {
      return;
    }
    try {
      await navigator.clipboard.writeText(state.detailId);
      showToast("Invocation ID copied.");
    } catch (error) {
      showToast("Could not copy the invocation ID.", "error");
    }
  }

  function setActiveNav(sectionId) {
    var links = document.querySelectorAll("[data-nav]");
    for (var i = 0; i < links.length; i += 1) {
      if (links[i].dataset.nav === sectionId) {
        links[i].setAttribute("aria-current", "true");
      } else {
        links[i].removeAttribute("aria-current");
      }
    }
  }

  function bindEvents() {
    if (state.eventsBound) {
      return;
    }
    state.eventsBound = true;

    byId("auth-button").addEventListener("click", function () {
      if (state.auth.admin) {
        signOut();
      } else {
        openAuthDialog();
      }
    });
    byId("auth-gate-button").addEventListener("click", function () {
      openAuthDialog();
    });
    byId("auth-form").addEventListener("submit", submitAuth);
    byId("auth-cancel").addEventListener("click", closeAuthDialog);
    byId("auth-dismiss").addEventListener("click", closeAuthDialog);
    byId("auth-dialog").addEventListener("click", function (event) {
      if (event.target === byId("auth-dialog")) {
        closeAuthDialog();
      }
    });

    byId("detail-close").addEventListener("click", closeDetail);
    byId("detail-copy").addEventListener("click", copyInvocationId);
    byId("detail-dialog").addEventListener("close", function () {
      cleanupDetail();
    });
    byId("detail-dialog").addEventListener("click", function (event) {
      if (event.target === byId("detail-dialog")) {
        closeDetail();
      }
    });

    byId("deploy-form").addEventListener("submit", submitDeploy);
    byId("deploy-source").addEventListener("change", function () {
      updateDeploySourceFields();
      clearDeployError();
    });
    byId("deploy-stateful").addEventListener("change", function () {
      updateDeployStateFields();
      clearDeployError();
    });
    byId("deploy-reset").addEventListener("click", resetDeployForm);

    byId("invoke-form").addEventListener("submit", submitInvoke);
    byId("invoke-function").addEventListener("change", function (event) {
      state.selectedFunction = event.target.value;
      applyInvokeExample(event.target.value);
      clearInvokeError();
    });
    byId("invoke-event").addEventListener("input", function () {
      state.eventDirty = true;
    });
    byId("invoke-result-open").addEventListener("click", function () {
      if (state.lastInvocationId) {
        openDetail(state.lastInvocationId);
      }
    });

    byId("functions-grid").addEventListener("click", function (event) {
      var button = event.target.closest("[data-invoke-function]");
      if (button) {
        chooseFunction(button.dataset.invokeFunction);
      }
    });
    byId("invocations-body").addEventListener("click", function (event) {
      var button = event.target.closest("[data-inspect-id]");
      if (button) {
        openDetail(button.dataset.inspectId);
      }
    });
    byId("function-search").addEventListener("input", function (event) {
      state.functionQuery = event.target.value;
      renderFunctions();
    });
    byId("invocation-search").addEventListener("input", function (event) {
      state.invocationQuery = event.target.value;
      renderInvocations();
    });
    byId("invocation-status").addEventListener("change", function (event) {
      state.statusFilter = event.target.value;
      renderInvocations();
    });
    document.addEventListener("visibilitychange", function () {
      if (!document.hidden && state.auth.read) {
        loadOverview();
        scheduleOverview(0);
      }
    });

    var sections = ["overview", "functions", "deploy", "invocations", "workers"];
    if ("IntersectionObserver" in window) {
      var observer = new IntersectionObserver(function (entries) {
        entries.forEach(function (entry) {
          if (entry.isIntersecting) {
            setActiveNav(entry.target.id);
          }
        });
      }, { rootMargin: "-28% 0px -62% 0px", threshold: 0 });
      sections.forEach(function (id) {
        var element = byId(id);
        if (element) {
          observer.observe(element);
        }
      });
    }
    setActiveNav("overview");
  }

  async function boot() {
    if (state.bootInFlight) {
      return;
    }
    state.bootInFlight = true;
    try {
      state.token = sessionStorage.getItem(STORAGE_KEY) || "";
    } catch (error) {
      state.token = "";
    }
    bindEvents();
    updateDeploySourceFields();
    updateDeployStateFields();
    try {
      state.system = await apiFetch("/v1/system", { noAuth: true });
      applySystem();
      await syncAuth();
      setConnection(true, "Live");
      applyChrome();
      if (state.auth.read) {
        await loadOverview();
        scheduleOverview(0);
      }
    } catch (error) {
      state.auth = { admin: false, admin_enabled: false, public_read: false, read: false };
      setConnection(false, "Offline");
      applyChrome();
      var chip = byId("mode-chip");
      chip.dataset.mode = "locked";
      chip.textContent = "Controller unreachable";
      byId("auth-gate").hidden = false;
      byId("app-content").hidden = true;
      byId("auth-button").hidden = true;
      byId("auth-gate-button").hidden = true;
      var gateError = byId("gate-error");
      gateError.hidden = false;
      gateError.textContent = "The controller is unreachable. Retrying automatically…";
      window.setTimeout(boot, 3000);
    } finally {
      state.bootInFlight = false;
    }
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot);
  } else {
    boot();
  }
})();
