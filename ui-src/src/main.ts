import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from "@modelcontextprotocol/ext-apps";

type TabId = "queue" | "processes" | "thresholds" | "events";

interface Thresholds {
  cpu_max: number;
  cpu_healthy: number;
  mem_max: number;
  mem_healthy: number;
  gpu_max: number;
  gpu_healthy: number;
  temp_max: number;
  temp_healthy: number;
}

interface UpdateInfo {
  current_version: string;
  latest_version: string;
  update_available: boolean;
  release_url: string;
  checked_at: number | null;
  checking: boolean;
  error: string;
}

interface Snapshot {
  timestamp: number;
  health_state: "healthy" | "elevated" | "throttled";
  breach_reasons: string[];
  margin_reasons: string[];
  cpu: { percent: number; cores: number; perf_percent: number | null };
  memory: { percent: number; total_gb: number; used_gb: number; avail_gb: number };
  gpu: { name: string; percent: number; dedicated_mb: number; shared_mb: number };
  temperature: { available: boolean; temp_c: number | null; source: string; note: string };
  heavy_processes: ProcessEntry[];
  top_processes: ProcessEntry[];
  history: { ts: number; cpu: number; mem: number; gpu: number; temp: number | null }[];
  config: {
    guard_enabled: boolean;
    auto_pause_managed: boolean;
    auto_pause_external: boolean;
    hook_gate_enabled: boolean;
    max_concurrent_tasks: number;
    thresholds: Thresholds;
  };
  tasks: TaskEntry[];
  paused_external: { pid: number; name: string; reason: string }[];
  blocked_attempts: { id: string; command: string; cwd: string; reason: string; ts: number }[];
  events: { ts: number; kind: string; message: string }[];
  update?: UpdateInfo;
}

interface ProcessEntry {
  pid: number;
  name: string;
  cpu_percent: number;
  gpu_percent: number;
  ram_mb: number;
  score: number;
  is_heavy: boolean;
  protected: boolean;
  paused: boolean;
}

interface TaskEntry {
  id: string;
  label: string;
  command: string;
  priority: "high" | "normal" | "low";
  status: string;
  pid: number | null;
  exit_code: number | null;
  pause_count: number;
  pause_reason: string;
  output_tail: string[];
}

const app = new App({ name: "Resource Guard", version: "1.1.1" }, {});

let snapshot: Snapshot | null = null;
let activeTab: TabId = "queue";
let renderedTab: TabId | null = null;
let showAllProcs = false;
let expandedLogs = new Set<string>();
let inFlightPoll = false;
let statusMessage = "";
let draftConfig: Snapshot["config"] | null = null;
let dismissedUpdateVersion = "";

function esc(value: unknown): string {
  return String(value ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtTime(ts: number): string {
  try {
    return new Date(ts * 1000).toLocaleTimeString([], {
      hour: "2-digit",
      minute: "2-digit",
      second: "2-digit",
    });
  } catch {
    return "";
  }
}

function barColor(val: number, healthy: number, max: number): string {
  if (val > max) return "var(--danger)";
  if (val > healthy) return "var(--warn)";
  return "var(--ok)";
}

function sparklineSvg(values: (number | null)[], maxScale: number, stroke: string): string {
  const valid = values.map((v) => (v == null ? null : Math.max(0, Math.min(maxScale, v))));
  const pts: string[] = [];
  const w = 140;
  const h = 22;
  const n = Math.max(2, valid.length);
  valid.forEach((v, i) => {
    if (v == null) return;
    const x = (i / (n - 1)) * w;
    const y = h - (v / maxScale) * (h - 4) - 2;
    pts.push(`${x.toFixed(1)},${y.toFixed(1)}`);
  });
  if (pts.length < 2) {
    return `<svg class="sparkline" viewBox="0 0 ${w} ${h}"></svg>`;
  }
  return `<svg class="sparkline" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
    <polyline fill="none" stroke="${stroke}" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" points="${pts.join(" ")}" />
  </svg>`;
}

function renderMetricCard(opts: {
  title: string;
  valueText: string;
  subText: string;
  pct: number | null;
  healthyTickPct: number;
  maxTickPct: number;
  history: (number | null)[];
  scale: number;
  breached: boolean;
  elevated: boolean;
}): string {
  const pct = opts.pct ?? 0;
  const color =
    opts.pct == null
      ? "var(--fg-2)"
      : barColor(opts.pct, opts.healthyTickPct * (opts.scale / 100), opts.maxTickPct * (opts.scale / 100));
  const cls = opts.breached ? "breached" : opts.elevated ? "elevated" : "";
  return `
    <div class="metric-card ${cls}">
      <div class="metric-top">
        <span class="metric-name">${esc(opts.title)}</span>
        <span class="metric-val" style="color:${color}">${esc(opts.valueText)}</span>
      </div>
      <div class="bar-wrap">
        <div class="bar-fill" style="width:${Math.min(100, Math.max(0, pct))}%;background:${color}"></div>
        <div class="bar-tick tick-healthy" style="left:${Math.min(99, Math.max(1, opts.healthyTickPct))}%" title="Margen saludable"></div>
        <div class="bar-tick tick-max" style="left:${Math.min(99, Math.max(1, opts.maxTickPct))}%" title="Umbral seguro máximo"></div>
      </div>
      ${sparklineSvg(opts.history, opts.scale, color)}
      <div class="metric-sub" title="${esc(opts.subText)}">${esc(opts.subText)}</div>
    </div>
  `;
}

function statusBadge(status: string): string {
  const labels: Record<string, string> = {
    running: "Ejecutando",
    paused: "Pausada",
    queued: "En cola",
    completed: "Completada",
    failed: "Error",
    canceled: "Cancelada",
    interrupted: "Interrumpida",
  };
  return `<span class="badge badge-${esc(status)}">${esc(labels[status] || status)}</span>`;
}

function renderQueueItems(snap: Snapshot): string {
  if (snap.tasks.length === 0) {
    return `<div class="card muted">No hay tareas en cola todavía. Puedes lanzar una arriba o esperar a que el agente envíe tareas pesadas.</div>`;
  }
  return snap.tasks
    .map((t) => {
      const showLog = expandedLogs.has(t.id);
      const canPause = t.status === "running";
      const canResume = t.status === "paused";
      const canPromote = t.status === "queued" && t.priority !== "high";
      const canCancel = ["running", "paused", "queued"].includes(t.status);
      const canRemove = ["completed", "failed", "canceled", "interrupted"].includes(t.status);
      return `
        <div class="task-item">
          <div class="row">
            <strong style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(t.label)}</strong>
            ${statusBadge(t.status)}
          </div>
          <div class="mono muted" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(t.command)}</div>
          <div class="row muted">
            <span>Prioridad: ${esc(t.priority)}${t.pid ? ` · PID ${t.pid}` : ""}${t.pause_count ? ` · Pausas: ${t.pause_count}` : ""}</span>
            ${t.exit_code !== null && t.exit_code !== undefined ? `<span>Código ${t.exit_code}</span>` : ""}
          </div>
          ${t.pause_reason ? `<div class="muted" style="color:var(--warn)">${esc(t.pause_reason)}</div>` : ""}
          <div class="actions-inline">
            ${canPause ? `<button class="btn" data-task-act="pause" data-id="${esc(t.id)}">Pausar</button>` : ""}
            ${canResume ? `<button class="btn btn-ok" data-task-act="resume" data-id="${esc(t.id)}">Reanudar</button>` : ""}
            ${canPromote ? `<button class="btn" data-task-act="promote" data-id="${esc(t.id)}">Priorizar</button>` : ""}
            ${canCancel ? `<button class="btn btn-danger" data-task-act="cancel" data-id="${esc(t.id)}">Cancelar</button>` : ""}
            ${canRemove ? `<button class="btn" data-task-act="remove" data-id="${esc(t.id)}">Quitar</button>` : ""}
            ${t.output_tail?.length ? `<button class="btn" data-toggle-log="${esc(t.id)}">${showLog ? "Ocultar salida" : "Ver salida"}</button>` : ""}
          </div>
          ${showLog && t.output_tail?.length ? `<div class="log-box mono">${esc(t.output_tail.join("\n"))}</div>` : ""}
        </div>
      `;
    })
    .join("");
}

function renderProcessItems(snap: Snapshot): string {
  const list = showAllProcs ? snap.top_processes : snap.heavy_processes;
  if (list.length === 0) {
    return `<div class="card muted">Sin procesos pesados por encima del umbral de actividad en este momento.</div>`;
  }
  return list
    .map((p) => {
      const badge = p.paused
        ? `<span class="badge badge-paused">Pausado</span>`
        : p.protected
          ? `<span class="badge">Protegido</span>`
          : p.is_heavy
            ? `<span class="badge badge-failed">Pesado</span>`
            : "";
      const actionBtn = p.protected
        ? ""
        : p.paused
          ? `<button class="btn btn-ok" data-proc-act="resume" data-pid="${p.pid}">Reanudar</button>`
          : `<button class="btn btn-danger" data-proc-act="pause" data-pid="${p.pid}">Pausar</button>`;
      return `
        <div class="proc-item">
          <div class="row">
            <strong style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(p.name)}</strong>
            <div class="actions-inline">${badge}${actionBtn}</div>
          </div>
          <div class="row muted mono">
            <span>PID ${p.pid}</span>
            <span>CPU ${p.cpu_percent}% · GPU ${p.gpu_percent}% · RAM ${p.ram_mb.toFixed(0)} MB</span>
          </div>
        </div>
      `;
    })
    .join("");
}

function renderThresholdsTab(snap: Snapshot): string {
  const cfg = draftConfig ?? snap.config;
  const th = cfg.thresholds;
  return `
    <form id="thresholds-form" class="panel">
      <div class="card">
        <strong>Políticas de protección</strong>
        <label class="switch-row">
          <span>Pausar tareas gestionadas al superar umbral</span>
          <input type="checkbox" name="auto_pause_managed" ${cfg.auto_pause_managed ? "checked" : ""} />
        </label>
        <label class="switch-row">
          <span>Bloquear comandos pesados del agente (hook)</span>
          <input type="checkbox" name="hook_gate_enabled" ${cfg.hook_gate_enabled ? "checked" : ""} />
        </label>
        <div class="row">
          <span>Máximo de tareas simultáneas</span>
          <input class="input" style="width:68px" type="number" min="1" max="8" name="max_concurrent_tasks" value="${cfg.max_concurrent_tasks}" />
        </div>
      </div>

      <div class="card">
        <div class="row"><strong>Umbrales y margen saludable</strong><span class="muted">Máx. / Reanuda</span></div>
        <div class="threshold-row">
          <label>CPU (%)</label>
          <input class="input" type="number" min="20" max="99" name="cpu_max" value="${th.cpu_max}" title="Umbral máximo seguro" />
          <input class="input" type="number" min="10" max="95" name="cpu_healthy" value="${th.cpu_healthy}" title="Margen saludable" />
        </div>
        <div class="threshold-row">
          <label>Memoria (%)</label>
          <input class="input" type="number" min="20" max="99" name="mem_max" value="${th.mem_max}" title="Umbral máximo seguro" />
          <input class="input" type="number" min="10" max="95" name="mem_healthy" value="${th.mem_healthy}" title="Margen saludable" />
        </div>
        <div class="threshold-row">
          <label>GPU (%)</label>
          <input class="input" type="number" min="20" max="99" name="gpu_max" value="${th.gpu_max}" title="Umbral máximo seguro" />
          <input class="input" type="number" min="10" max="95" name="gpu_healthy" value="${th.gpu_healthy}" title="Margen saludable" />
        </div>
        <div class="threshold-row">
          <label>Temp. (°C)</label>
          <input class="input" type="number" min="45" max="105" name="temp_max" value="${th.temp_max}" title="Umbral máximo seguro" />
          <input class="input" type="number" min="35" max="95" name="temp_healthy" value="${th.temp_healthy}" title="Margen saludable" />
        </div>
        <div class="row" style="margin-top:4px">
          <button type="button" class="btn" id="btn-reset-thresholds">Valores seguros</button>
          <button type="submit" class="btn btn-primary">Guardar cambios</button>
        </div>
      </div>

      <div class="card">
        <div class="row">
          <span class="muted">Versión v${esc(snap.update?.current_version || "1.1.0")}</span>
          <button type="button" class="btn" id="btn-check-update">
            ${snap.update?.checking ? "Comprobando…" : "Comprobar actualizaciones"}
          </button>
        </div>
        ${snap.update?.error ? `<div class="muted">${esc(snap.update.error)}</div>` : ""}
      </div>
    </form>
  `;
}

function renderEventsTab(snap: Snapshot): string {
  if (!snap.events.length) {
    return `<div class="card muted">Sin eventos registrados todavía.</div>`;
  }
  return `
    <div class="panel">
      ${snap.events
        .map(
          (ev) => `
        <div class="event-item">
          <div class="row">
            <span class="badge">${esc(ev.kind)}</span>
            <span class="muted mono">${esc(fmtTime(ev.ts))}</span>
          </div>
          <div>${esc(ev.message)}</div>
        </div>
      `,
        )
        .join("")}
    </div>
  `;
}

function ensureShell(root: HTMLElement): void {
  if (root.querySelector("#scroll-body")) return;
  root.innerHTML = `
    <div class="app">
      <header class="header">
        <div class="header-title">
          <h1>Monitor de recursos</h1>
          <div id="header-status" class="status-pill status-healthy">
            <span class="status-dot"></span>
            <span>Margen saludable</span>
          </div>
        </div>
        <div id="header-actions" class="header-actions"></div>
      </header>
      <div id="scroll-body" class="scroll-body">
        <div id="status-msg"></div>
        <div id="update-section"></div>
        <div id="metrics-section" class="metrics-grid"></div>
        <div id="banner-section"></div>
        <div id="blocked-section"></div>
        <nav id="tabs-nav" class="tabs">
          <button class="tab-btn active" data-tab="queue">Cola (0)</button>
          <button class="tab-btn" data-tab="processes">Pesados (0)</button>
          <button class="tab-btn" data-tab="thresholds">Umbrales</button>
          <button class="tab-btn" data-tab="events">Eventos</button>
        </nav>
        <div id="tab-content"></div>
      </div>
    </div>
  `;
}

function setHtmlIfChanged(el: HTMLElement | null, html: string): void {
  if (!el) return;
  if (el.innerHTML !== html) {
    el.innerHTML = html;
  }
}

function render(): void {
  const root = document.getElementById("root");
  if (!root) return;
  if (!snapshot) {
    root.innerHTML = `<div class="app"><div class="scroll-body"><div class="card">Conectando con Resource Guard…</div></div></div>`;
    return;
  }

  ensureShell(root);

  const scrollEl = document.getElementById("scroll-body");
  const prevScrollTop = scrollEl ? scrollEl.scrollTop : 0;

  const snap = snapshot;
  const th = snap.config.thresholds;
  const stateLabel =
    snap.health_state === "throttled"
      ? "Umbral superado · Pausando"
      : snap.health_state === "elevated"
        ? "Margen ajustado"
        : "Margen saludable";

  const pausedCount =
    snap.tasks.filter((t) => t.status === "paused").length + snap.paused_external.length;
  const queuedCount = snap.tasks.filter((t) => t.status === "queued").length;

  const tempVal =
    snap.temperature.available && snap.temperature.temp_c !== null ? snap.temperature.temp_c : null;
  const tempPct = tempVal !== null ? Math.min(100, tempVal) : null;

  const statusEl = document.getElementById("header-status");
  if (statusEl) {
    const cls = `status-pill status-${snap.health_state}`;
    if (statusEl.className !== cls) statusEl.className = cls;
    setHtmlIfChanged(statusEl, `<span class="status-dot"></span><span>${esc(stateLabel)}</span>`);
  }

  setHtmlIfChanged(
    document.getElementById("header-actions"),
    `${pausedCount > 0 ? `<button class="btn btn-ok" id="btn-resume-all">Reanudar (${pausedCount})</button>` : ""}
     <button class="btn ${snap.config.guard_enabled ? "btn-primary" : ""}" id="btn-toggle-guard">
       ${snap.config.guard_enabled ? "Guardia activa" : "Solo observar"}
     </button>`,
  );

  setHtmlIfChanged(
    document.getElementById("status-msg"),
    statusMessage ? `<div class="banner">${esc(statusMessage)}</div>` : "",
  );

  const upd = snap.update;
  const updateHtml =
    upd && upd.update_available && dismissedUpdateVersion !== upd.latest_version
      ? `<div class="banner banner-warn">
          <div class="row">
            <strong>Actualización v${esc(upd.latest_version)} disponible</strong>
            <button class="btn" id="btn-dismiss-update">Ocultar</button>
          </div>
          <div class="mono muted">git -C "$env:USERPROFILE\\.gemini\\config\\plugins\\resource-guard" pull</div>
          <div class="actions-inline">
            <button class="btn btn-primary" id="btn-open-release" data-url="${esc(upd.release_url)}">Ver release</button>
          </div>
        </div>`
      : "";
  setHtmlIfChanged(document.getElementById("update-section"), updateHtml);

  setHtmlIfChanged(
    document.getElementById("metrics-section"),
    renderMetricsGrid(snap, th, tempVal, tempPct),
  );

  const bannerHtml =
    snap.breach_reasons.length > 0
      ? `<div class="banner banner-danger"><strong>Protección activa:</strong> ${esc(snap.breach_reasons.join(" · "))}</div>`
      : snap.margin_reasons.length > 0
        ? `<div class="banner banner-warn"><strong>Esperando margen saludable:</strong> ${esc(snap.margin_reasons.join(" · "))}</div>`
        : "";
  setHtmlIfChanged(document.getElementById("banner-section"), bannerHtml);

  const blockedHtml = snap.blocked_attempts?.length
    ? snap.blocked_attempts
        .slice(0, 3)
        .map(
          (b) => `
        <div class="banner banner-warn">
          <div class="row"><strong>Comando detenido por umbral</strong><span class="muted mono">${esc(fmtTime(b.ts))}</span></div>
          <div class="mono" style="white-space:pre-wrap;word-break:break-all">${esc(b.command)}</div>
          <div class="actions-inline">
            <button class="btn btn-primary" data-blocked-enq="${esc(b.id)}">Encolar ahora</button>
            <button class="btn" data-blocked-dis="${esc(b.id)}">Descartar</button>
          </div>
        </div>
      `,
        )
        .join("")
    : "";
  setHtmlIfChanged(document.getElementById("blocked-section"), blockedHtml);

  const tabsNav = document.getElementById("tabs-nav");
  if (tabsNav) {
    const qBtn = tabsNav.querySelector<HTMLElement>('[data-tab="queue"]');
    const pBtn = tabsNav.querySelector<HTMLElement>('[data-tab="processes"]');
    if (qBtn) qBtn.textContent = `Cola (${queuedCount})`;
    if (pBtn) pBtn.textContent = `Pesados (${snap.heavy_processes.length})`;
    tabsNav.querySelectorAll<HTMLElement>("[data-tab]").forEach((btn) => {
      btn.classList.toggle("active", btn.dataset.tab === activeTab);
    });
  }

  const tabContentEl = document.getElementById("tab-content");
  if (tabContentEl) {
    const tabChanged = renderedTab !== activeTab;
    if (activeTab === "queue") {
      if (tabChanged || !tabContentEl.querySelector("#enqueue-form")) {
        tabContentEl.innerHTML = `
          <div class="panel">
            <form id="enqueue-form" class="card form-grid">
              <div class="row"><strong>Nueva tarea supervisada</strong><span class="muted">Se encola si no hay margen</span></div>
              <input class="input" name="label" placeholder="Etiqueta (ej. Compilar proyecto)" />
              <input class="input mono" name="command" placeholder="Comando PowerShell (ej. npm run build)" required />
              <div class="form-row">
                <select class="select" name="priority">
                  <option value="normal">Prioridad normal</option>
                  <option value="high">Prioridad alta</option>
                  <option value="low">Prioridad baja</option>
                </select>
                <button class="btn btn-primary" type="submit">Añadir a la cola</button>
              </div>
            </form>
            <div id="queue-tasks-list" class="panel"></div>
          </div>
        `;
      }
      setHtmlIfChanged(document.getElementById("queue-tasks-list"), renderQueueItems(snap));
    } else if (activeTab === "processes") {
      if (tabChanged || !tabContentEl.querySelector("#procs-list")) {
        tabContentEl.innerHTML = `
          <div class="panel">
            <div class="card">
              <label class="switch-row">
                <span>Auto-pausar procesos pesados externos</span>
                <input type="checkbox" id="toggle-auto-ext" ${snap.config.auto_pause_external ? "checked" : ""} />
              </label>
              <label class="switch-row">
                <span>Mostrar todos los procesos principales</span>
                <input type="checkbox" id="toggle-all-procs" ${showAllProcs ? "checked" : ""} />
              </label>
            </div>
            <div id="procs-list" class="panel"></div>
          </div>
        `;
      } else {
        const autoExt = document.getElementById("toggle-auto-ext") as HTMLInputElement | null;
        if (autoExt && autoExt.checked !== snap.config.auto_pause_external) {
          autoExt.checked = snap.config.auto_pause_external;
        }
      }
      setHtmlIfChanged(document.getElementById("procs-list"), renderProcessItems(snap));
    } else if (activeTab === "thresholds") {
      if (tabChanged || !tabContentEl.querySelector("#thresholds-form")) {
        tabContentEl.innerHTML = renderThresholdsTab(snap);
      }
    } else if (activeTab === "events") {
      setHtmlIfChanged(tabContentEl, renderEventsTab(snap));
    }
    renderedTab = activeTab;
  }

  if (scrollEl && Math.abs(scrollEl.scrollTop - prevScrollTop) > 1) {
    scrollEl.scrollTop = prevScrollTop;
  }
}

function renderMetricsGrid(
  snap: Snapshot,
  th: Thresholds,
  tempVal: number | null,
  tempPct: number | null,
): string {
  const cpuPerf = snap.cpu.perf_percent != null ? ` · Rend. ${snap.cpu.perf_percent.toFixed(0)}%` : "";
  return [
    renderMetricCard({
      title: "CPU",
      valueText: `${snap.cpu.percent.toFixed(0)}%`,
      subText: `${snap.cpu.cores} núcleos${cpuPerf}`,
      pct: snap.cpu.percent,
      healthyTickPct: th.cpu_healthy,
      maxTickPct: th.cpu_max,
      history: snap.history.map((h) => h.cpu),
      scale: 100,
      breached: snap.cpu.percent > th.cpu_max,
      elevated: snap.cpu.percent > th.cpu_healthy,
    }),
    renderMetricCard({
      title: "Memoria",
      valueText: `${snap.memory.percent.toFixed(0)}%`,
      subText: `${snap.memory.used_gb}/${snap.memory.total_gb} GB`,
      pct: snap.memory.percent,
      healthyTickPct: th.mem_healthy,
      maxTickPct: th.mem_max,
      history: snap.history.map((h) => h.mem),
      scale: 100,
      breached: snap.memory.percent > th.mem_max,
      elevated: snap.memory.percent > th.mem_healthy,
    }),
    renderMetricCard({
      title: "GPU",
      valueText: `${snap.gpu.percent.toFixed(0)}%`,
      subText: `${snap.gpu.name} · ${snap.gpu.dedicated_mb.toFixed(0)} MB`,
      pct: snap.gpu.percent,
      healthyTickPct: th.gpu_healthy,
      maxTickPct: th.gpu_max,
      history: snap.history.map((h) => h.gpu),
      scale: 100,
      breached: snap.gpu.percent > th.gpu_max,
      elevated: snap.gpu.percent > th.gpu_healthy,
    }),
    renderMetricCard({
      title: "Temperatura",
      valueText: tempVal !== null ? `${tempVal.toFixed(0)}°C` : "Sin sensor",
      subText: snap.temperature.note,
      pct: tempPct,
      healthyTickPct: th.temp_healthy,
      maxTickPct: th.temp_max,
      history: snap.history.map((h) => h.temp),
      scale: 110,
      breached: tempVal !== null && tempVal > th.temp_max,
      elevated: tempVal !== null && tempVal > th.temp_healthy,
    }),
  ].join("");
}

async function callAppTool(name: string, args: Record<string, unknown> = {}): Promise<void> {
  try {
    const res = await app.callServerTool({ name, arguments: args });
    const sc = res?.structuredContent as Record<string, unknown> | undefined;
    if (sc?.snapshot) {
      snapshot = sc.snapshot as Snapshot;
    } else if (sc?.health_state) {
      snapshot = sc as unknown as Snapshot;
    }
    const resultObj = sc?.result as Record<string, unknown> | undefined;
    if (resultObj && resultObj.ok === false && resultObj.error) {
      statusMessage = String(resultObj.error);
    } else {
      statusMessage = "";
    }
    render();
  } catch (err) {
    statusMessage = `Error al comunicar con el servidor: ${String(err)}`;
    render();
  }
}

async function pollSnapshot(): Promise<void> {
  if (inFlightPoll || document.visibilityState === "hidden") return;
  inFlightPoll = true;
  try {
    const res = await app.callServerTool({ name: "app_get_snapshot", arguments: {} });
    const sc = res?.structuredContent as unknown as Snapshot | undefined;
    if (sc && sc.health_state) {
      snapshot = sc;
      render();
    }
  } catch {
    // Silent retry on next tick
  } finally {
    inFlightPoll = false;
  }
}

document.addEventListener("click", (ev) => {
  const target = ev.target as HTMLElement | null;
  if (!target) return;

  const tabBtn = target.closest<HTMLElement>("[data-tab]");
  if (tabBtn) {
    activeTab = tabBtn.dataset.tab as TabId;
    if (activeTab === "thresholds" && snapshot) {
      draftConfig = structuredClone(snapshot.config);
    }
    render();
    return;
  }

  if (target.id === "btn-toggle-guard" && snapshot) {
    void callAppTool("app_configure", { guard_enabled: !snapshot.config.guard_enabled });
    return;
  }

  if (target.id === "btn-check-update") {
    renderedTab = null;
    void callAppTool("app_check_update", {});
    return;
  }

  if (target.id === "btn-dismiss-update" && snapshot?.update) {
    dismissedUpdateVersion = snapshot.update.latest_version;
    render();
    return;
  }

  if (target.id === "btn-open-release") {
    const url = target.dataset.url;
    if (url && url.startsWith("https://github.com/vcjpierre/antigravity-resource-guard/")) {
      void app.openLink({ url });
    }
    return;
  }

  if (target.id === "btn-resume-all") {
    void callAppTool("app_resume_all", {});
    return;
  }

  if (target.id === "btn-reset-thresholds") {
    draftConfig = null;
    renderedTab = null;
    void callAppTool("app_configure", {
      max_concurrent_tasks: 1,
      auto_pause_managed: true,
      hook_gate_enabled: true,
      thresholds: {
        cpu_max: 80,
        cpu_healthy: 62,
        mem_max: 85,
        mem_healthy: 72,
        gpu_max: 85,
        gpu_healthy: 68,
        temp_max: 82,
        temp_healthy: 72,
      },
    });
    return;
  }

  const taskBtn = target.closest<HTMLElement>("[data-task-act]");
  if (taskBtn) {
    void callAppTool("app_task_action", {
      task_id: taskBtn.dataset.id,
      action: taskBtn.dataset.taskAct,
    });
    return;
  }

  const logBtn = target.closest<HTMLElement>("[data-toggle-log]");
  if (logBtn) {
    const id = logBtn.dataset.toggleLog!;
    if (expandedLogs.has(id)) expandedLogs.delete(id);
    else expandedLogs.add(id);
    render();
    return;
  }

  const procBtn = target.closest<HTMLElement>("[data-proc-act]");
  if (procBtn) {
    void callAppTool("app_process_action", {
      pid: Number(procBtn.dataset.pid),
      action: procBtn.dataset.procAct,
    });
    return;
  }

  const blkEnq = target.closest<HTMLElement>("[data-blocked-enq]");
  if (blkEnq) {
    void callAppTool("app_dismiss_blocked", { attempt_id: blkEnq.dataset.blockedEnq, enqueue: true });
    return;
  }

  const blkDis = target.closest<HTMLElement>("[data-blocked-dis]");
  if (blkDis) {
    void callAppTool("app_dismiss_blocked", { attempt_id: blkDis.dataset.blockedDis, enqueue: false });
  }
});

document.addEventListener("change", (ev) => {
  const target = ev.target as HTMLInputElement | null;
  if (!target) return;
  if (target.id === "toggle-auto-ext") {
    void callAppTool("app_configure", { auto_pause_external: target.checked });
  } else if (target.id === "toggle-all-procs") {
    showAllProcs = target.checked;
    render();
  }
});

document.addEventListener("submit", (ev) => {
  ev.preventDefault();
  const form = ev.target as HTMLFormElement;
  if (form.id === "enqueue-form") {
    const fd = new FormData(form);
    const command = String(fd.get("command") || "").trim();
    if (!command) return;
    void callAppTool("app_enqueue_task", {
      label: String(fd.get("label") || ""),
      command,
      priority: String(fd.get("priority") || "normal"),
    });
    form.reset();
    return;
  }

  if (form.id === "thresholds-form") {
    const fd = new FormData(form);
    draftConfig = null;
    renderedTab = null;
    void callAppTool("app_configure", {
      auto_pause_managed: fd.get("auto_pause_managed") === "on",
      hook_gate_enabled: fd.get("hook_gate_enabled") === "on",
      max_concurrent_tasks: Number(fd.get("max_concurrent_tasks") || 1),
      thresholds: {
        cpu_max: Number(fd.get("cpu_max") || 80),
        cpu_healthy: Number(fd.get("cpu_healthy") || 62),
        mem_max: Number(fd.get("mem_max") || 85),
        mem_healthy: Number(fd.get("mem_healthy") || 72),
        gpu_max: Number(fd.get("gpu_max") || 85),
        gpu_healthy: Number(fd.get("gpu_healthy") || 68),
        temp_max: Number(fd.get("temp_max") || 82),
        temp_healthy: Number(fd.get("temp_healthy") || 72),
      },
    });
  }
});

app.ontoolresult = (result) => {
  const sc = result?.structuredContent as unknown as Snapshot | undefined;
  if (sc && sc.health_state) {
    snapshot = sc;
    render();
  }
};

app.onhostcontextchanged = (ctx) => {
  if (ctx.theme) applyDocumentTheme(ctx.theme);
  if (ctx.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
};

async function init(): Promise<void> {
  render();
  await app.connect();
  const ctx = app.getHostContext();
  if (ctx?.theme) applyDocumentTheme(ctx.theme);
  if (ctx?.styles?.variables) applyHostStyleVariables(ctx.styles.variables);
  await pollSnapshot();
  window.setInterval(() => {
    void pollSnapshot();
  }, 1200);
}

void init();
