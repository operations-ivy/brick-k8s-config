// deps.brick.nozdormu.cloud: six views over two halves, cluster.json (the
// deps-feed job, live) and topology.yaml (curated). See index.html.
"use strict";

const COLOR = {
  void: "#111318", panel: "#161b24", raised: "#1a202b", edge: "#3a4350", text: "#93b3d7", dim: "#5a6a80",
  slate: "#6f86a3", blue: "#3e9fe1", violet: "#9b60e4", ok: "#6fb3a0", warn: "#cfd2a8", err: "#c25f73", cyan: "#5fc4e8",
};
// Namespaces and flows take their colour from the theme's accents (ANSI 1-14, docs/theme.md).
const ACCENTS = ["#3e9fe1", "#9b60e4", "#6fb3a0", "#5fc4e8", "#cfd2a8", "#e07a90", "#b98af0", "#8fd4bd",
                 "#6bbcf5", "#a9b49a", "#8adcf5", "#c25f73", "#d4e3f5", "#93b3d7"];
const TELEMETRY = new Set(["svc:monitoring/otel-collector-opentelemetry-collector", "svc:monitoring/pushgateway-prometheus-pushgateway"]);
const GiB = 2 ** 30;

const S = { cluster: null, topo: null, view: null, built: {}, ix: null };

// --- small helpers ------------------------------------------------------------

const $ = (sel) => document.querySelector(sel);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const bytes = (n) => n >= GiB ? `${(n / GiB).toFixed(n >= 100 * GiB ? 0 : 1)} GiB` : n >= 2 ** 20 ? `${Math.round(n / 2 ** 20)} MiB` : `${Math.round(n / 1024)} KiB`;
const cores = (n) => n >= 1 ? `${n.toFixed(n >= 10 ? 0 : 1)} cores` : `${Math.round(n * 1000)}m`;
const nsColor = d3.scaleOrdinal(ACCENTS);
const short = (id) => id.replace(/^(wl|svc|host|ext|route|pvc|topic|disk|thing):/, "");
function hashColor(s) { return nsColor(s); }

function age(iso) {
  const min = (Date.now() - Date.parse(iso)) / 60000;
  return min < 1 ? "just now" : min < 90 ? `${Math.round(min)} min ago` : `${Math.round(min / 60)} h ago`;
}

const tipEl = () => $("#tip");
function tip(ev, html) {
  const t = tipEl();
  t.innerHTML = html; t.style.display = "block";
  const w = t.offsetWidth, h = t.offsetHeight;
  t.style.left = `${Math.min(ev.clientX + 14, innerWidth - w - 8)}px`;
  t.style.top = `${Math.min(ev.clientY + 14, innerHeight - h - 8)}px`;
}
function untip() { tipEl().style.display = "none"; }

function defs(svg) {
  const d = svg.append("defs");
  const f = d.append("filter").attr("id", "glow").attr("x", "-50%").attr("y", "-50%").attr("width", "200%").attr("height", "200%");
  f.append("feGaussianBlur").attr("stdDeviation", 2.4).attr("result", "b");
  const m = f.append("feMerge"); m.append("feMergeNode").attr("in", "b"); m.append("feMergeNode").attr("in", "SourceGraphic");
  for (const [id, c] of [["arrow", COLOR.slate], ["arrow-hi", COLOR.blue], ["arrow-flow", COLOR.violet]]) {
    d.append("marker").attr("id", id).attr("viewBox", "0 -4 8 8").attr("refX", 8).attr("refY", 0)
      .attr("markerWidth", 7).attr("markerHeight", 7).attr("orient", "auto")
      .append("path").attr("d", "M0,-4L8,0L0,4").attr("fill", c);
  }
  return d;
}

// --- the data: load and index -------------------------------------------------

async function load() {
  const [cluster, topo] = await Promise.all([
    fetch("cluster.json", { cache: "no-store" }).then((r) => (r.ok ? r.json() : null)).catch(() => null),
    fetch("topology.yaml", { cache: "no-store" }).then((r) => r.text()).then((t) => jsyaml.load(t)),
  ]);
  S.cluster = cluster || { nodes: [], workloads: [], pods: [], services: [], routes: [], volumes: [], apps: [], edges: [], disks: [], exporters: [] };
  S.topo = topo;
  S.ix = index(S.cluster, topo);
  const live = $("#live");
  if (!cluster) { live.className = "none"; live.innerHTML = "feed <b>missing</b>: curated half only"; }
  else {
    const min = (Date.now() - Date.parse(cluster.generated)) / 60000;
    live.className = min > 60 ? "none" : min > 25 ? "stale" : "";
    live.innerHTML = `feed <b>${age(cluster.generated)}</b> &middot; ${cluster.workloads.length} workloads &middot; ${cluster.pods.length} pods &middot; ${cluster.edges.length} links`;
    live.title = cluster.generated;
  }
}

function index(c, t) {
  const by = (list, key = "id") => new Map(list.map((x) => [x[key], x]));
  const ix = {
    wl: by(c.workloads), svc: by(c.services), node: by(c.nodes), pod: by(c.pods), vol: by(c.volumes), app: by(c.apps),
    host: by(t.hosts || []), ext: by(t.externals || []), seg: by(t.segments || []),
    podsOf: d3.group(c.pods, (p) => p.workload), podsOn: d3.group(c.pods, (p) => p.node),
    disksOf: d3.group(c.disks || [], (d) => d.host),
    up: new Map((c.exporters || []).map((e) => [e.host, e.up])),
    volsOf: new Map(), routesTo: new Map(),
  };
  for (const v of c.volumes) for (const w of v.workloads) (ix.volsOf.get(w) || ix.volsOf.set(w, []).get(w)).push(v);
  for (const r of c.routes) for (const s of r.services) {
    for (const w of ix.svc.get(s)?.workloads || []) (ix.routesTo.get(w) || ix.routesTo.set(w, []).get(w)).push(r.host);
  }
  for (const r of t.caddy_routes || []) {
    const id = r.to.includes("/") ? r.to : r.to;
    (ix.routesTo.get(id) || ix.routesTo.set(id, []).get(id)).push(r.host);
  }
  return ix;
}

// A reference from topology.yaml or an edge, as a typed id.
function resolve(ref) {
  const ix = S.ix;
  if (/^(wl|svc|host|ext|route|pvc|topic|disk|thing):/.test(ref)) return ref;
  if (ref.includes("/")) return ix.wl.has(ref) ? `wl:${ref}` : ix.svc.has(ref) ? `svc:${ref}` : `wl:${ref}`;
  if (ix.host.has(ref) || ix.node.has(ref)) return `host:${ref}`;
  if (ix.ext.has(ref)) return `ext:${ref}`;
  return `ext:${ref}`;
}

// Chart-made names, shortened for display (the id stays whole).
const PRETTY = [
  [/^prometheus-kube-prometheus-stack-prometheus$/, "prometheus"], [/^alertmanager-kube-prometheus-stack-alertmanager$/, "alertmanager"],
  [/^kube-prometheus-stack-(grafana|kube-state-metrics|operator)$/, "$1"], [/^kube-prometheus-stack-prometheus-node-exporter$/, "node-exporter"],
  [/^otel-collector-opentelemetry-collector$/, "otel-collector"], [/^pushgateway-prometheus-pushgateway$/, "pushgateway"],
  [/^prometheus-kube-prometheus-stack-prometheus-db-prometheus-kube-prometheus-stack-prometheus-0$/, "prometheus-db-0"],
];
const pretty = (name) => PRETTY.reduce((s, [re, to]) => s.replace(re, to), name);

function label(id) {
  const k = id.split(":")[0], v = short(id);
  if (k === "host") return S.ix.host.get(v)?.label || v;
  if (k === "ext") return S.ix.ext.get(v)?.label || v;
  if (k === "svc" && v === "default/kubernetes") return "Kubernetes API";
  if (k === "wl" || k === "pvc") return pretty(v.split("/").pop());
  if (k === "topic") return `topic ${v}`;
  return v;
}

function healthOf(w) {
  if (!w) return "unknown";
  if (w.kind === "CronJob") return w.suspended ? "warn" : "ok";
  if (w.wanted == null) return (S.ix.podsOf.get(w.id) || []).every((p) => p.ready || p.phase === "Succeeded") ? "ok" : "err";
  if (w.wanted === 0) return "warn";
  return (w.ready || 0) >= w.wanted ? "ok" : (w.ready || 0) > 0 ? "warn" : "err";
}
const HEALTH = { ok: COLOR.ok, warn: COLOR.warn, err: COLOR.err, unknown: COLOR.dim };

// --- the side panel -------------------------------------------------------------

function openPanel(html) { $("#panel-body").innerHTML = html; $("#panel").classList.add("on"); }
function closePanel() { $("#panel").classList.remove("on"); }

function kv(pairs) {
  return `<dl class="kv">${pairs.filter(([, v]) => v != null && v !== "" && !(Array.isArray(v) && !v.length))
    .map(([k, v]) => `<dt>${esc(k)}</dt><dd>${Array.isArray(v) ? v.map(esc).join("<br>") : v}</dd>`).join("")}</dl>`;
}
function meter(used, total, text) {
  const pct = total ? Math.min(100, (100 * used) / total) : 0;
  return `<div class="dim" style="font-size:12px">${esc(text)}</div><div class="meter"><i style="width:${pct}%"></i></div>`;
}
const go = (id, text) => `<span class="go" data-go="${esc(id)}">${esc(text ?? label(id))}</span>`;

function show(id) {
  const [k, ...rest] = id.split(":"), v = rest.join(":");
  if (k === "wl") return showWorkload(v);
  if (k === "host") return showHost(v);
  if (k === "ext") return showExt(v);
  if (k === "svc") return showService(v);
  if (k === "pvc") return showVolume(v);
  if (k === "route") return showRoute(v);
  const what = { topic: "Kafka topic", disk: "folder on a host", thing: "part of a flow" }[k];
  if (what) openPanel(`<div class="kind">${what}</div><h2>${esc(v)}</h2>${flowsWith(id)}`);
}

function edgesOf(id) {
  const out = S.cluster.edges.filter((e) => e.from === id);
  const inn = S.cluster.edges.filter((e) => e.to === id || (id.startsWith("wl:") &&
    (S.ix.svc.get(short(e.to))?.workloads || []).includes(short(id))));
  return { out, inn };
}

function showWorkload(wid) {
  const w = S.ix.wl.get(wid), ix = S.ix;
  if (!w) return openPanel(`<h2>${esc(wid)}</h2><p class="dim">Not in the cluster's feed (curated only, or gone).</p>`);
  const pods = ix.podsOf.get(wid) || [];
  const { out, inn } = edgesOf(`wl:${wid}`);
  const app = ix.app.get(w.app);
  const h = healthOf(w);
  openPanel(`<div class="kind">${esc(w.kind)} &middot; ${esc(w.ns)}</div><h2>${esc(w.name)}</h2>
    <p class="${h}">${w.kind === "CronJob" ? `schedule ${esc(w.schedule)}${w.suspended ? " (suspended)" : ""}`
      : `${w.ready ?? pods.filter((p) => p.ready).length}/${w.wanted ?? pods.length} ready`}</p>
    ${kv([["images", w.images], ["runs on", w.nodes.map((n) => go(`host:${n}`, n)).join(", ")],
          ["node selector", w.nodeSelector ? Object.entries(w.nodeSelector).map(([a, b]) => `${a}=${b}`) : null],
          ["argo app", app ? `${esc(app.id)} <span class="${app.health === "Healthy" ? "ok" : "warn"}">${esc(app.sync)} / ${esc(app.health)}</span>` : null],
          ["hosts", (ix.routesTo.get(wid) || []).map((r) => go(`route:${r}`, r)).join("<br>")]])}
    ${out.length ? `<h3>Talks to</h3><ul>${out.map((e) => `<li>${go(e.to, short(e.to))}<div class="why">${esc(e.where.join(", "))}</div></li>`).join("")}</ul>` : ""}
    ${inn.length ? `<h3>Used by</h3><ul>${inn.map((e) => `<li>${go(e.from, short(e.from))}<div class="why">${esc(e.where.join(", "))}</div></li>`).join("")}</ul>` : ""}
    ${(ix.volsOf.get(wid) || []).length ? `<h3>Volumes</h3><ul>${ix.volsOf.get(wid).map((v) => `<li>${go(`pvc:${v.id}`, v.name)} ${bytes(v.size)} on ${esc(v.node)}</li>`).join("")}</ul>` : ""}
    ${pods.length ? `<h3>Pods</h3><ul>${pods.map((p) => `<li><span class="${p.ready || p.phase === "Succeeded" ? "ok" : "err"}">${esc(p.name)}</span> <span class="dim">${esc(p.node || "unscheduled")}${p.restarts ? `, ${p.restarts} restarts` : ""}</span></li>`).join("")}</ul>` : ""}
    ${flowsWith(`wl:${wid}`)}`);
}

function showHost(id) {
  const ix = S.ix, h = ix.host.get(id) || { id, label: id }, n = ix.node.get(id);
  const pods = ix.podsOn.get(id) || [];
  const disks = ix.disksOf.get(id) || [];
  let live = "";
  if (n) {
    const cpu = d3.sum(pods, (p) => p.cpu), mem = d3.sum(pods, (p) => p.mem);
    live = `<p class="${n.ready ? "ok" : "err"}">${n.ready ? "Ready" : "NOT READY"}${n.unschedulable ? ", cordoned" : ""}${n.pressure.length ? `, ${esc(n.pressure.join(", "))}` : ""}</p>
      ${kv([["k3s", n.version], ["arch", n.arch], ["os", n.os], ["kernel", n.kernel], ["address", n.address],
            ["roles", n.roles.join(", ") || "worker"], ["taints", n.taints], ["labels", Object.entries(n.labels).map(([a, b]) => `${a}=${b}`)]])}
      <h3>Requests</h3>${meter(cpu, n.cpu, `cpu ${cores(cpu)} of ${cores(n.cpu)}`)}${meter(mem, n.mem, `memory ${bytes(mem)} of ${bytes(n.mem)}`)}
      ${meter(pods.length, n.maxPods, `pods ${pods.length} of ${n.maxPods}`)}`;
  } else if (ix.up.has(id)) {
    live = `<p class="${ix.up.get(id) ? "ok" : "err"}">node-exporter ${ix.up.get(id) ? "up" : "DOWN"}</p>`;
  }
  const vols = S.cluster.volumes.filter((v) => v.node === id);
  openPanel(`<div class="kind">${esc(h.kind || "host")}${h.segment ? ` &middot; ${esc(ix.seg.get(h.segment)?.label || h.segment)}` : ""}</div>
    <h2>${esc(h.label || id)}</h2>${live}
    ${kv([["role", esc(h.role)], ["hardware", esc(h.hardware)], ["addresses", h.addresses]])}
    ${disks.length ? `<h3>Disks</h3>${disks.map((d) => meter(d.size - d.free, d.size, `${d.mounts.join(", ")}  ${bytes(d.size - d.free)} of ${bytes(d.size)}`)).join("")}` : ""}
    ${(h.links || []).length ? `<h3>Links</h3><ul>${h.links.map((l) => `<li>${esc(l.medium)} to ${go(`host:${l.to}`, l.to)}${l.note ? `<div class="why">${esc(l.note)}</div>` : ""}</li>`).join("")}</ul>` : ""}
    ${vols.length ? `<h3>Volumes here</h3><ul>${vols.map((v) => `<li>${go(`pvc:${v.id}`, v.id)} ${bytes(v.size)}</li>`).join("")}</ul>` : ""}
    ${pods.length ? `<h3>Pods (${pods.length})</h3><ul>${d3.sort(pods, (p) => p.id).map((p) => `<li>${go(`wl:${p.workload}`, p.id)}</li>`).join("")}</ul>` : ""}
    ${usedBy(`host:${id}`)}${flowsWith(`host:${id}`)}`);
}

function usedBy(id) {
  const inn = S.cluster.edges.filter((e) => e.to === id);
  return inn.length ? `<h3>Named in the config of</h3><ul>${inn.map((e) => `<li>${go(e.from, short(e.from))}<div class="why">${esc(e.where.join(", "))}</div></li>`).join("")}</ul>` : "";
}

function showExt(id) {
  const e = S.ix.ext.get(id) || { id };
  openPanel(`<div class="kind">internet service</div><h2>${esc(e.label || id)}</h2>
    ${kv([["role", esc(e.role)], ["domains", e.domains]])}${usedBy(`ext:${id}`)}${flowsWith(`ext:${id}`)}`);
}

function showService(id) {
  const s = S.ix.svc.get(id);
  if (!s) return openPanel(`<h2>${esc(id)}</h2>`);
  openPanel(`<div class="kind">service &middot; ${esc(s.ns)}</div><h2>${esc(id === "default/kubernetes" ? "Kubernetes API" : s.name)}</h2>
    ${kv([["type", s.type], ["ports", s.ports], ["external", s.external], ["selects", s.workloads.map((w) => go(`wl:${w}`, w)).join("<br>")]])}
    ${usedBy(`svc:${id}`)}`);
}

function showVolume(id) {
  const v = S.ix.vol.get(id);
  if (!v) return;
  openPanel(`<div class="kind">volume claim${v.ns ? ` &middot; ${esc(v.ns)}` : ""}</div><h2>${esc(v.name)}</h2>
    <p class="${v.phase === "Bound" ? "ok" : "warn"}">${esc(v.phase)}</p>
    ${kv([["size", bytes(v.size)], ["class", v.class], ["volume", v.pv], ["reclaim", v.reclaim], ["node", v.node ? go(`host:${v.node}`, v.node) : null],
          ["path", v.path], ["used by", v.workloads.map((w) => go(`wl:${w}`, w)).join("<br>")]])}
    <p class="dim">local-path sizes are what was asked for, not a limit: the folder can grow to its disk.</p>`);
}

function showRoute(host) {
  const r = S.cluster.routes.filter((x) => x.host === host);
  const c = (S.topo.caddy_routes || []).filter((x) => x.host === host);
  openPanel(`<div class="kind">host name</div><h2>${esc(host)}</h2>
    <p><a href="https://${esc(host.split("/")[0])}" target="_blank" rel="noopener">open</a></p>
    ${r.map((x) => kv([["via", x.via], ["services", x.services.map((s) => go(`svc:${s}`, s)).join("<br>")],
      ["workloads", x.services.flatMap((s) => S.ix.svc.get(s)?.workloads || []).map((w) => go(`wl:${w}`, w)).join("<br>")]])).join("")}
    ${c.map((x) => kv([["via", `Caddy, ${x.via}`], ["to", go(resolve(x.to), x.to)], ["what", esc(x.note)]])).join("")}`);
}

function flowsWith(id) {
  const fs = (S.topo.flows || []).filter((f) => f.hops.some((h) => resolve(h.from) === id || resolve(h.to) === id));
  return fs.length ? `<h3>Data flows</h3><ul>${fs.map((f) => `<li><span class="go" data-flow="${esc(f.id)}">${esc(f.name)}</span></li>`).join("")}</ul>` : "";
}

// --- view 1: topology -----------------------------------------------------------

function buildTopology(el) {
  const W = el.clientWidth, H = el.clientHeight, ix = S.ix, t = S.topo;
  const tier = { internet: 0.09, lan: 0.38, vip: 0.55, gateway: 0.62, wired: 0.78, node: 0.92 };
  const nodes = [{ id: "seg:internet", kind: "cloud", label: "INTERNET", fy: H * tier.internet, fx: W / 2 }];
  for (const e of t.externals || []) nodes.push({ id: `ext:${e.id}`, kind: "external", label: e.label, ty: H * (tier.internet + 0.06) });
  for (const h of t.hosts || []) {
    const ty = h.kind === "node" ? (h.id === "sprawl-worker-3" ? H * tier.gateway : H * tier.node)
      : h.kind === "switch" ? H * tier.wired : h.kind === "vip" ? H * tier.vip : h.kind === "router" ? H * 0.24 : H * tier.lan;
    nodes.push({ id: `host:${h.id}`, kind: h.kind, label: h.label || h.id, host: h, ty });
  }
  const byId = new Map(nodes.map((n) => [n.id, n]));
  const links = [];
  for (const e of t.externals || []) links.push({ source: `ext:${e.id}`, target: "seg:internet", medium: "net" });
  for (const h of t.hosts || []) for (const l of h.links || []) {
    const target = l.to === "internet" ? "seg:internet" : `host:${l.to}`;
    if (byId.has(target)) links.push({ source: `host:${h.id}`, target, medium: l.medium, note: l.note, off: /off/.test(l.note || "") });
  }
  const svg = d3.select(el).append("svg");
  defs(svg);
  // Segment bands behind everything.
  const bands = [["LAN 192.168.1.0/24  Wi-Fi", tier.lan - 0.1, tier.vip + 0.03, COLOR.cyan],
                 ["WIRED 10.77.0.0/24  GS308", tier.wired - 0.08, 1, COLOR.blue]];
  svg.append("g").selectAll("g").data(bands).join("g").call((g) => {
    g.append("rect").attr("x", 10).attr("width", W - 20).attr("y", (d) => H * d[1]).attr("height", (d) => H * (d[2] - d[1]) - 10)
      .attr("rx", 10).attr("fill", (d) => d[3]).attr("fill-opacity", 0.04).attr("stroke", (d) => d[3]).attr("stroke-opacity", 0.25).attr("stroke-dasharray", "4 6");
    g.append("text").attr("x", 22).attr("y", (d) => H * d[1] + 18).attr("fill", (d) => d[3]).attr("opacity", 0.7).attr("font-size", 12).attr("letter-spacing", 2).text((d) => d[0]);
  });
  const style = {
    wired: { c: COLOR.blue, w: 3, dash: null }, wifi: { c: COLOR.cyan, w: 1.6, dash: "5 6", flow: true },
    uplink: { c: COLOR.violet, w: 3, dash: "8 6", flow: true }, net: { c: COLOR.violet, w: 1, dash: "2 5" },
    vip: { c: COLOR.warn, w: 1.4, dash: "1 5" },
  };
  const link = svg.append("g").selectAll("path").data(links).join("path").attr("fill", "none")
    .attr("stroke", (d) => (style[d.medium] || style.net).c).attr("stroke-width", (d) => (style[d.medium] || style.net).w)
    .attr("stroke-dasharray", (d) => (d.off ? "1 7" : (style[d.medium] || style.net).dash))
    .attr("opacity", (d) => (d.off ? 0.35 : 0.85))
    .attr("class", (d) => ((style[d.medium] || {}).flow && !d.off ? "flowing slow" : null))
    .on("mousemove", (ev, d) => tip(ev, `<b>${esc(d.medium)}</b> ${esc(label(typeof d.source === "object" ? d.source.id : d.source))} - ${esc(label(typeof d.target === "object" ? d.target.id : d.target))}${d.note ? `<br>${esc(d.note)}` : ""}`))
    .on("mouseout", untip);
  const node = svg.append("g").selectAll("g").data(nodes).join("g").attr("cursor", "pointer")
    .on("click", (ev, d) => d.id.startsWith("seg:") ? null : show(d.id))
    .on("mousemove", (ev, d) => tip(ev, topoTip(d))).on("mouseout", untip)
    .call(d3.drag().on("start", (ev, d) => { if (!ev.active) sim.alphaTarget(0.2).restart(); d.fx = d.x; d.fy = d.y; })
      .on("drag", (ev, d) => { d.fx = ev.x; d.fy = ev.y; })
      .on("end", (ev, d) => { if (!ev.active) sim.alphaTarget(0); if (d.kind !== "cloud") { d.fx = null; d.fy = null; } }));
  node.each(function (d) { drawTopoNode(d3.select(this), d); });
  const sim = d3.forceSimulation(nodes)
    .force("link", d3.forceLink(links).id((d) => d.id).distance((l) => (l.medium === "net" ? 70 : l.medium === "wired" ? 60 : 110)).strength(0.25))
    .force("charge", d3.forceManyBody().strength(-420))
    .force("y", d3.forceY((d) => d.ty ?? H / 2).strength(0.9))
    .force("x", d3.forceX(W / 2).strength(0.04))
    .force("collide", d3.forceCollide((d) => (d.kind === "node" ? 72 : d.kind === "cloud" ? 60 : 44)))
    .on("tick", () => {
      for (const d of nodes) { d.x = Math.max(60, Math.min(W - 60, d.x)); d.y = Math.max(30, Math.min(H - 30, d.y)); }
      link.attr("d", (d) => `M${d.source.x},${d.source.y}L${d.target.x},${d.target.y}`);
      node.attr("transform", (d) => `translate(${d.x},${d.y})`);
    });
  el.insertAdjacentHTML("beforeend", `<div class="note">Solid blue: the cable. Cyan dashes: Wi-Fi (faint: switched off, kept as the watchdog's fallback). Yellow dots: a kube-vip address and the node holding it. Drag anything; click for detail.</div>`);
}

function topoTip(d) {
  const ix = S.ix, h = d.host;
  if (d.kind === "node") {
    const n = ix.node.get(h.id);
    return `<b>${esc(h.label)}</b> ${n ? `<span class="${n.ready ? "ok" : "err"}">${n.ready ? "Ready" : "NOT READY"}</span> ${esc(n.version)}<br>${(ix.podsOn.get(h.id) || []).length} pods` : ""}<br>${esc(h.role || "")}`;
  }
  if (h) return `<b>${esc(h.label || h.id)}</b>${ix.up.has(h.id) ? ` <span class="${ix.up.get(h.id) ? "ok" : "err"}">${ix.up.get(h.id) ? "up" : "DOWN"}</span>` : ""}<br>${esc(h.role || "")}`;
  if (d.kind === "external") return `<b>${esc(d.label)}</b><br>${esc(ix.ext.get(short(d.id))?.role || "")}`;
  return esc(d.label);
}

function drawTopoNode(g, d) {
  const ix = S.ix;
  if (d.kind === "cloud") {
    g.append("ellipse").attr("rx", 70).attr("ry", 24).attr("fill", COLOR.raised).attr("stroke", COLOR.violet).attr("class", "glow");
    g.append("text").attr("text-anchor", "middle").attr("dy", 5).attr("fill", COLOR.violet).attr("letter-spacing", 3).text(d.label);
    return;
  }
  if (d.kind === "node") {
    const n = ix.node.get(d.host.id), pods = (ix.podsOn.get(d.host.id) || []).length;
    const ok = n ? n.ready : null;
    g.append("rect").attr("x", -66).attr("y", -26).attr("width", 132).attr("height", 52).attr("rx", 6)
      .attr("fill", COLOR.panel).attr("stroke", ok === false ? COLOR.err : COLOR.blue).attr("stroke-width", 1.6).attr("class", "glow");
    g.append("circle").attr("cx", -54).attr("cy", -13).attr("r", 4).attr("fill", ok == null ? COLOR.dim : ok ? COLOR.ok : COLOR.err)
      .attr("class", ok === false ? "pulse" : null);
    g.append("text").attr("x", -44).attr("y", -9).attr("fill", COLOR.blue).attr("font-size", 14).text(d.label);
    g.append("text").attr("x", -58).attr("y", 7).attr("fill", COLOR.dim).attr("font-size", 11)
      .text(n ? `${n.arch} ${n.version.replace(/\+k3s\d+/, "")}` : "not in the feed");
    g.append("text").attr("x", -58).attr("y", 20).attr("fill", COLOR.slate).attr("font-size", 11)
      .text(n ? `${pods} pods${n.taints.length ? "  tainted" : ""}` : "");
    return;
  }
  const up = ix.up.has(d.host?.id) ? ix.up.get(d.host.id) : null;
  const ring = up == null ? COLOR.slate : up ? COLOR.ok : COLOR.err;
  if (d.kind === "external") {
    g.append("path").attr("d", d3.symbol(d3.symbolDiamond2 || d3.symbolDiamond, 380)).attr("fill", COLOR.raised).attr("stroke", COLOR.violet);
  } else if (d.kind === "vip") {
    g.append("path").attr("d", d3.symbol(d3.symbolDiamond, 300)).attr("fill", COLOR.raised).attr("stroke", COLOR.warn);
  } else if (d.kind === "switch") {
    g.append("rect").attr("x", -46).attr("y", -10).attr("width", 92).attr("height", 20).attr("rx", 3).attr("fill", COLOR.raised).attr("stroke", COLOR.blue);
    for (let i = 0; i < 8; i++) g.append("rect").attr("x", -40 + i * 10.5).attr("y", -4).attr("width", 7).attr("height", 7).attr("fill", COLOR.void).attr("stroke", COLOR.slate).attr("stroke-width", 0.6);
  } else if (d.kind === "router") {
    g.append("path").attr("d", d3.symbol(d3.symbolSquare2 || d3.symbolSquare, 500)).attr("fill", COLOR.raised).attr("stroke", COLOR.cyan).attr("class", "glow");
  } else {
    g.append("circle").attr("r", d.kind === "client" ? 9 : 13).attr("fill", COLOR.raised).attr("stroke", ring).attr("stroke-width", 1.8)
      .attr("class", up === false ? "pulse" : null);
  }
  g.append("text").attr("text-anchor", "middle").attr("y", d.kind === "switch" ? 26 : 28).attr("font-size", 12)
    .attr("fill", d.kind === "external" ? COLOR.violet : COLOR.text).text(d.label);
}

// --- view 2: dependencies -------------------------------------------------------

function depsGraph(opts) {
  const ix = S.ix, c = S.cluster, nodes = new Map(), links = [];
  const add = (id, extra) => { if (!nodes.has(id)) nodes.set(id, { id, ...extra }); return nodes.get(id); };
  for (const w of c.workloads) if (!opts.hiddenNs.has(w.ns)) add(`wl:${w.id}`, { type: "wl", ns: w.ns, w });
  const wlIds = (svcRef) => (ix.svc.get(svcRef)?.workloads || []).filter((w) => !opts.hiddenNs.has(ix.wl.get(w)?.ns));
  for (const e of c.edges) {
    if (!nodes.has(e.from)) continue;
    if (!opts.telemetry && TELEMETRY.has(e.to)) continue;
    if (e.to.startsWith("svc:")) {
      const targets = wlIds(short(e.to));
      if (targets.length) { for (const t of targets) if (`wl:${t}` !== e.from) links.push({ source: e.from, target: `wl:${t}`, kind: "config", e }); }
      else if (!opts.hiddenNs.has(short(e.to).split("/")[0]) || short(e.to) === "default/kubernetes") {
        add(e.to, { type: "svc" }); links.push({ source: e.from, target: e.to, kind: "config", e });
      }
    } else if (opts.hosts) { add(e.to, { type: e.to.split(":")[0] }); links.push({ source: e.from, target: e.to, kind: "config", e }); }
  }
  if (opts.routes) {
    for (const r of c.routes) {
      const ws = r.services.flatMap(wlIds);
      if (!ws.length) continue;
      add(`route:${r.host}`, { type: "route" });
      for (const w of ws) links.push({ source: `route:${r.host}`, target: `wl:${w}`, kind: "route" });
    }
  }
  if (opts.volumes) {
    for (const v of c.volumes) for (const w of v.workloads) {
      if (!nodes.has(`wl:${w}`)) continue;
      add(`pvc:${v.id}`, { type: "pvc", ns: v.ns, v });
      links.push({ source: `wl:${w}`, target: `pvc:${v.id}`, kind: "volume" });
    }
  }
  if (opts.flows) {
    for (const f of S.topo.flows || []) for (const h of f.hops) {
      const a = resolve(h.from), b = resolve(h.to);
      if (!opts.hosts && (!a.startsWith("wl:") || !b.startsWith("wl:"))) continue;
      if ((a.startsWith("wl:") && !nodes.has(a)) || (b.startsWith("wl:") && !nodes.has(b))) continue;
      add(a, { type: a.split(":")[0] }); add(b, { type: b.split(":")[0] });
      links.push({ source: a, target: b, kind: "flow", flow: f, hop: h });
    }
  }
  if (opts.isolated === false) {
    const linked = new Set(links.flatMap((l) => [l.source, l.target]));
    for (const id of [...nodes.keys()]) if (!linked.has(id)) nodes.delete(id);
  }
  return { nodes: [...nodes.values()], links };
}

function buildDeps(el) {
  const ix = S.ix, allNs = [...new Set(S.cluster.workloads.map((w) => w.ns))].sort();
  const opts = { hiddenNs: new Set(["kube-system", "node-feature-discovery", "nvidia", "kubernetes-dashboard"]),
                 telemetry: false, hosts: true, routes: true, volumes: true, flows: false, isolated: false };
  el.innerHTML = `<div class="bar"><input type="search" placeholder="find a workload, host, name..." id="deps-q">
    <span class="label">show</span>
    ${["routes", "volumes", "hosts", "telemetry", "flows", "isolated"].map((k) => `<button class="chip${opts[k] ? " on" : ""}" data-opt="${k}">${k}</button>`).join("")}
    <span class="label">namespaces</span>
    ${allNs.map((n) => `<button class="chip${opts.hiddenNs.has(n) ? " off" : " on"}" data-ns="${esc(n)}" style="${opts.hiddenNs.has(n) ? "" : `background:${hashColor(n)};border-color:${hashColor(n)}`}">${esc(n)}</button>`).join("")}
    </div><div class="note">From the live config: an arrow is "named in the config of" (env, args, a mounted ConfigMap), a host name's route, or a claimed volume. Telemetry (every app to the OTel collector and the Pushgateway) is hidden by default. Scroll to zoom, drag to move, click for detail.</div>`;
  const svg = d3.select(el).append("svg");
  defs(svg);
  const root = svg.append("g");
  svg.call(d3.zoom().scaleExtent([0.2, 4]).on("zoom", (ev) => root.attr("transform", ev.transform)));
  const W = el.clientWidth, H = el.clientHeight;
  let sim;
  function render() {
    root.selectAll("*").remove();
    if (sim) sim.stop();
    const { nodes, links } = depsGraph(opts);
    const hullG = root.append("g"), linkG = root.append("g"), nodeG = root.append("g");
    const r = (d) => (d.type === "wl" ? 7 + Math.sqrt((ix.podsOf.get(d.w.id) || []).length || 1) * 3 : d.type === "route" ? 5 : 8);
    const link = linkG.selectAll("path").data(links).join("path").attr("fill", "none")
      .attr("stroke", (d) => (d.kind === "flow" ? COLOR.violet : d.kind === "route" ? COLOR.cyan : d.kind === "volume" ? COLOR.warn : COLOR.slate))
      .attr("stroke-width", (d) => (d.kind === "flow" ? 1.8 : 1.2)).attr("stroke-opacity", 0.75)
      .attr("stroke-dasharray", (d) => (d.kind === "volume" ? "2 3" : d.kind === "flow" ? "6 6" : null))
      .attr("class", (d) => (d.kind === "flow" ? "flowing" : null))
      .attr("marker-end", (d) => (d.kind === "flow" ? "url(#arrow-flow)" : "url(#arrow)"))
      .on("mousemove", (ev, d) => tip(ev, d.kind === "flow" ? `<b>${esc(d.flow.name)}</b><br>${esc(d.hop.data || "")}`
        : d.e ? `<b>${esc(label(d.source.id))}</b> to <b>${esc(label(d.target.id))}</b><br>${esc(d.e.where.join(", "))}` : esc(d.kind)))
      .on("mouseout", untip);
    const node = nodeG.selectAll("g").data(nodes).join("g").attr("cursor", "pointer")
      .on("click", (ev, d) => { ev.stopPropagation(); focus(d); show(d.id); })
      .on("mousemove", (ev, d) => tip(ev, depsTip(d))).on("mouseout", untip)
      .call(d3.drag().on("start", (ev, d) => { if (!ev.active) sim.alphaTarget(0.25).restart(); d.fx = d.x; d.fy = d.y; })
        .on("drag", (ev, d) => { d.fx = ev.x; d.fy = ev.y; })
        .on("end", (ev, d) => { if (!ev.active) sim.alphaTarget(0); d.fx = null; d.fy = null; }));
    node.each(function (d) {
      const g = d3.select(this), col = d.ns ? hashColor(d.ns) : d.type === "ext" ? COLOR.violet : d.type === "host" ? COLOR.cyan : d.type === "route" ? COLOR.cyan : COLOR.text;
      if (d.type === "wl") {
        const h = healthOf(d.w);
        g.append("circle").attr("r", r(d)).attr("fill", COLOR.void).attr("stroke", col).attr("stroke-width", 2.2)
          .attr("stroke-dasharray", d.w.kind === "CronJob" ? "3 2" : d.w.kind === "DaemonSet" ? "8 2" : null);
        if (d.w.kind === "StatefulSet") g.append("circle").attr("r", r(d) + 3.5).attr("fill", "none").attr("stroke", col).attr("stroke-opacity", 0.5);
        g.append("circle").attr("r", 3).attr("fill", HEALTH[h]).attr("class", h === "err" ? "pulse" : null);
      } else if (d.type === "pvc") {
        g.append("rect").attr("x", -6).attr("y", -6).attr("width", 12).attr("height", 12).attr("fill", COLOR.void).attr("stroke", COLOR.warn).attr("transform", "rotate(45)");
      } else if (d.type === "route") {
        g.append("path").attr("d", d3.symbol(d3.symbolTriangle, 70)).attr("fill", COLOR.cyan).attr("transform", "rotate(90)");
      } else if (d.type === "ext") {
        g.append("path").attr("d", d3.symbol(d3.symbolDiamond, 200)).attr("fill", COLOR.raised).attr("stroke", COLOR.violet).attr("class", "glow");
      } else if (d.type === "host") {
        g.append("rect").attr("x", -9).attr("y", -7).attr("width", 18).attr("height", 14).attr("rx", 2).attr("fill", COLOR.raised).attr("stroke", COLOR.cyan);
      } else {
        g.append("circle").attr("r", 8).attr("fill", COLOR.raised).attr("stroke", COLOR.text);
      }
      g.append("text").attr("x", (d.type === "wl" ? r(d) : 9) + 4).attr("y", 4).attr("font-size", d.type === "route" || d.type === "pvc" ? 10 : 12)
        .attr("fill", d.type === "route" ? COLOR.cyan : d.type === "pvc" ? COLOR.warn : COLOR.text).attr("opacity", d.type === "route" || d.type === "pvc" ? 0.7 : 1)
        .text(d.type === "route" ? short(d.id).replace(".brick.nozdormu.cloud", "") : label(d.id));
    });
    // Each namespace gets an anchor on an ellipse; its nodes are pulled there, so
    // its hull stays a tight island. Everything else (hosts, internet, names)
    // floats between them.
    const top = el.querySelector(".bar").offsetHeight + 30, cy = (H + top) / 2;
    const spaces = d3.sort([...new Set(nodes.filter((d) => d.ns).map((d) => d.ns))]);
    const anchor = new Map(spaces.map((ns, i) => {
      const a = (2 * Math.PI * i) / spaces.length;
      return [ns, [W / 2 + Math.cos(a) * W * 0.36, cy + Math.sin(a) * (H - top) * 0.36]];
    }));
    const home = (d) => anchor.get(d.ns) || [W / 2, cy];
    sim = d3.forceSimulation(nodes)
      .force("link", d3.forceLink(links).id((d) => d.id).distance((l) => (l.kind === "volume" ? 26 : l.kind === "route" ? 40 : 90))
        .strength((l) => (l.source.ns && l.source.ns === l.target.ns ? 0.6 : 0.04)))
      .force("charge", d3.forceManyBody().strength(-180).distanceMax(320))
      .force("x", d3.forceX((d) => home(d)[0]).strength((d) => (d.ns ? 0.22 : 0.02)))
      .force("y", d3.forceY((d) => home(d)[1]).strength((d) => (d.ns ? 0.22 : 0.02)))
      .force("collide", d3.forceCollide((d) => (d.type === "wl" ? r(d) + 14 : 14)))
      .on("tick", () => {
        link.attr("d", (d) => {
          const dx = d.target.x - d.source.x, dy = d.target.y - d.source.y, len = Math.hypot(dx, dy) || 1;
          const rt = d.target.type === "wl" ? r(d.target) + 3 : 10;
          const tx = d.target.x - (dx / len) * rt, ty = d.target.y - (dy / len) * rt;
          return `M${d.source.x},${d.source.y}Q${(d.source.x + tx) / 2 + dy * 0.08},${(d.source.y + ty) / 2 - dx * 0.08} ${tx},${ty}`;
        });
        for (const d of nodes) d.y = Math.max(top, d.y);
        node.attr("transform", (d) => `translate(${d.x},${d.y})`);
        hulls();
      });
    // A glow-edged hull around each namespace.
    const line = d3.line().curve(d3.curveCatmullRomClosed.alpha(1));
    function hulls() {
      const groups = d3.group(nodes.filter((d) => d.ns), (d) => d.ns);
      hullG.selectAll("g").data([...groups], ([ns]) => ns).join((enter) => {
        const g = enter.append("g");
        g.append("path").attr("fill", ([ns]) => hashColor(ns)).attr("fill-opacity", 0.05).attr("stroke", ([ns]) => hashColor(ns)).attr("stroke-opacity", 0.3);
        g.append("text").attr("font-size", 12).attr("letter-spacing", 2).attr("fill", ([ns]) => hashColor(ns)).attr("opacity", 0.75).text(([ns]) => ns.toUpperCase());
        return g;
      }).each(function ([, ms]) {
        const pts = ms.flatMap((d) => { const p = (d.type === "wl" ? r(d) : 8) + 14; return [[d.x - p, d.y - p], [d.x + p, d.y - p], [d.x + p, d.y + p], [d.x - p, d.y + p]]; });
        const hull = d3.polygonHull(pts);
        d3.select(this).select("path").attr("d", hull ? line(hull) : null);
        const top = d3.least(pts, (p) => p[1]);
        d3.select(this).select("text").attr("x", d3.mean(pts, (p) => p[0]) - 30).attr("y", top[1] - 4);
      });
    }
    function focus(d) {
      const near = new Set([d.id]);
      for (const l of links) { if (l.source.id === d.id) near.add(l.target.id); if (l.target.id === d.id) near.add(l.source.id); }
      node.classed("faded", (n) => !near.has(n.id));
      link.classed("faded", (l) => l.source.id !== d.id && l.target.id !== d.id)
        .attr("marker-end", (l) => (l.kind === "flow" ? "url(#arrow-flow)" : (l.source.id === d.id || l.target.id === d.id) ? "url(#arrow-hi)" : "url(#arrow)"));
    }
    svg.on("click", () => { node.classed("faded", false); link.classed("faded", false); });
    S.depsFocus = (id) => { const d = nodes.find((n) => n.id === id); if (d) { focus(d); } };
    $("#deps-q").oninput = (ev) => {
      const q = ev.target.value.trim().toLowerCase();
      node.classed("faded", (d) => q && !d.id.toLowerCase().includes(q));
      link.classed("faded", !!q);
    };
  }
  el.querySelector(".bar").addEventListener("click", (ev) => {
    const b = ev.target.closest("button");
    if (!b) return;
    if (b.dataset.opt) { opts[b.dataset.opt] = !opts[b.dataset.opt]; b.classList.toggle("on"); }
    if (b.dataset.ns) {
      const n = b.dataset.ns, hide = !opts.hiddenNs.has(n);
      hide ? opts.hiddenNs.add(n) : opts.hiddenNs.delete(n);
      b.classList.toggle("on", !hide); b.classList.toggle("off", hide);
      b.style.background = hide ? "" : hashColor(n); b.style.borderColor = hide ? "" : hashColor(n);
    }
    render();
  });
  render();
}

function depsTip(d) {
  if (d.type === "wl") {
    const w = d.w, h = healthOf(w);
    return `<b>${esc(w.id)}</b> <span class="dim">${esc(w.kind)}</span><br><span class="${h}">${w.kind === "CronJob" ? esc(w.schedule) : `${w.ready ?? "?"}/${w.wanted ?? "?"} ready`}</span> on ${esc(w.nodes.join(", ") || "-")}`;
  }
  if (d.type === "pvc") return `<b>${esc(d.v.id)}</b><br>${bytes(d.v.size)} on ${esc(d.v.node)}, ${esc(d.v.reclaim)}`;
  return `<b>${esc(label(d.id))}</b>`;
}

// --- view 3: data flow ----------------------------------------------------------

function flowColor(i) { return ACCENTS[i % ACCENTS.length]; }

function sankeyOf(flow) {
  const ids = new Map();
  for (const h of flow.hops) for (const ref of [h.from, h.to]) if (!ids.has(ref)) ids.set(ref, { id: ref, rid: resolve(ref) });
  return {
    nodes: [...ids.values()].map((n) => ({ ...n })),
    links: flow.hops.map((h) => ({ source: h.from, target: h.to, value: h.weight || 1, hop: h })),
  };
}

function drawSankey(svg, flow, color, W, H, big) {
  const { nodes, links } = sankeyOf(flow);
  const sk = d3.sankey().nodeId((d) => d.id).nodeWidth(big ? 14 : 8).nodePadding(big ? 18 : 8)
    .nodeAlign(d3.sankeyJustify).extent([[6, 6], [W - (big ? 220 : 120), H - 6]]);
  let g;
  try { g = sk({ nodes, links }); }
  catch (e) { svg.append("text").attr("x", 10).attr("y", 20).attr("fill", COLOR.err).text(`can't draw: ${e.message}`); return; }
  const kindColor = (n) => ({ ext: COLOR.violet, host: COLOR.cyan, topic: COLOR.warn, disk: COLOR.slate, thing: COLOR.text }[n.rid.split(":")[0]]
    || hashColor(short(n.rid).split("/")[0]));
  const path = d3.sankeyLinkHorizontal();
  const lg = svg.append("g").attr("fill", "none");
  lg.selectAll("path.base").data(g.links).join("path").attr("class", "base").attr("d", path)
    .attr("stroke", color).attr("stroke-opacity", 0.22).attr("stroke-width", (d) => Math.max(2, d.width));
  lg.selectAll("path.flowing").data(g.links).join("path").attr("class", "flowing").attr("d", path)
    .attr("stroke", color).attr("stroke-opacity", 0.9).attr("stroke-width", (d) => Math.max(1.2, d.width / 4))
    .style("animation-duration", (d, i) => `${1 + (i % 3) * 0.35}s`)
    .on("mousemove", (ev, d) => tip(ev, `<b>${esc(label(d.source.rid))}</b> to <b>${esc(label(d.target.rid))}</b><br>${esc(d.hop.data || "")}${d.hop.note ? `<br><span class="dim">${esc(d.hop.note)}</span>` : ""}${d.hop.src ? `<br><span class="dim">src: ${esc(d.hop.src)}</span>` : ""}`))
    .on("mouseout", untip);
  const ng = svg.append("g").selectAll("g").data(g.nodes).join("g").attr("cursor", big ? "pointer" : null)
    .on("click", (ev, d) => { if (big) { ev.stopPropagation(); show(d.rid); } });
  ng.append("rect").attr("x", (d) => d.x0).attr("y", (d) => d.y0).attr("width", (d) => d.x1 - d.x0)
    .attr("height", (d) => Math.max(2, d.y1 - d.y0)).attr("fill", kindColor).attr("class", "glow");
  const right = (d) => !big || d.x0 < (W - 220) / 2 || !d.sourceLinks.length;
  ng.append("text").attr("x", (d) => (right(d) ? d.x1 + 5 : d.x0 - 5)).attr("text-anchor", (d) => (right(d) ? "start" : "end"))
    .attr("y", (d) => (d.y0 + d.y1) / 2 + 4).attr("font-size", big ? 13 : 11)
    .attr("fill", (d) => (d.rid.startsWith("wl:") && !S.ix.wl.has(short(d.rid)) && S.cluster.workloads.length ? COLOR.err : COLOR.text))
    .text((d) => label(d.rid))
    .clone(true).lower().attr("stroke", COLOR.panel).attr("stroke-width", 4);
}

function buildFlow(el) {
  const flows = S.topo.flows || [];
  if (!flows.length) { el.innerHTML = `<div id="empty">No flows in topology.yaml yet.</div>`; return; }
  el.innerHTML = `<div class="bar"><button class="chip on" data-flow="">all</button>${flows.map((f, i) =>
    `<button class="chip" data-flow="${esc(f.id)}" style="color:${flowColor(i)}">${esc(f.name)}</button>`).join("")}</div>
    <div class="grid-cards"></div><div class="note">The curated data flows (topology.yaml), each hop checked against the repos. A red name is a workload the cluster no longer runs. Hover a band for what moves; open a flow to click through.</div>`;
  const grid = el.querySelector(".grid-cards");
  function all() {
    grid.style.display = "grid"; el.querySelector(".big")?.remove();
    grid.innerHTML = "";
    flows.forEach((f, i) => {
      const card = document.createElement("div");
      card.className = "card";
      card.innerHTML = `<h4 style="color:${flowColor(i)}">${esc(f.name)}</h4><p>${esc(f.summary || "")}</p>`;
      card.onclick = () => one(f.id);
      grid.append(card);
      const svg = d3.select(card).append("svg");
      drawSankey(svg, f, flowColor(i), card.clientWidth - 24, 220, false);
    });
  }
  function one(id) {
    const i = flows.findIndex((f) => f.id === id), f = flows[i];
    el.querySelectorAll(".bar .chip").forEach((b) => b.classList.toggle("on", b.dataset.flow === id));
    grid.style.display = "none"; el.querySelector(".big")?.remove();
    const box = document.createElement("div");
    box.className = "big"; box.style.cssText = "position:absolute;inset:56px 14px 34px 14px";
    box.innerHTML = `<div style="color:${flowColor(i)};font-size:18px;letter-spacing:1px">${esc(f.name)}</div><div class="dim" style="margin-bottom:6px">${esc(f.summary || "")}</div>`;
    el.append(box);
    const svg = d3.select(box).append("svg").style("height", "calc(100% - 50px)");
    drawSankey(svg, f, flowColor(i), box.clientWidth, box.clientHeight - 50, true);
  }
  S.flowOpen = one;
  el.querySelector(".bar").onclick = (ev) => {
    const b = ev.target.closest("button"); if (!b) return;
    if (!b.dataset.flow) { el.querySelectorAll(".bar .chip").forEach((x) => x.classList.toggle("on", x === b)); all(); }
    else one(b.dataset.flow);
  };
  all();
}

// --- view 4: storage ------------------------------------------------------------

function storageTree() {
  const ix = S.ix, root = { name: "brick", children: [] };
  const hosts = [...new Set([...(S.cluster.disks || []).map((d) => d.host)])].sort();
  for (const host of hosts) {
    const hn = { name: host, kind: "host", children: [] };
    const claims = S.cluster.volumes.filter((v) => v.node === host);
    for (const d of ix.disksOf.get(host) || []) {
      const mine = claims.filter((v) => v.path && d.mounts.some((m) => v.path.startsWith(m === "/" ? "/" : `${m}/`)) &&
        // longest mount wins: a claim under /var/lib/rancher/k3s/storage belongs to that mount, not to /
        !d3.max((ix.disksOf.get(host) || []).filter((o) => o !== d).flatMap((o) => o.mounts), (m) => (v.path.startsWith(`${m}/`) && m.length > d3.max(d.mounts, (x) => (v.path.startsWith(x === "/" ? "/" : `${x}/`) ? x.length : 0))) ? 1 : 0));
      const claimed = d3.sum(mine, (v) => v.size);
      const used = Math.max(0, d.size - d.free);
      const byNs = d3.group(mine, (v) => v.ns || "(released)");
      const dn = { name: d.mounts.join(" "), kind: "disk", disk: d, children: [
        ...[...byNs].map(([ns, vs]) => ({ name: ns, kind: "ns", children: vs.map((v) => ({ name: v.name, kind: "claim", v, value: v.size })) })),
        { name: "other data", kind: "used", value: Math.max(0, used - claimed) },
        { name: "free", kind: "free", value: d.free },
      ] };
      hn.children.push(dn);
    }
    root.children.push(hn);
  }
  return root;
}

function buildStorage(el) {
  const vols = S.cluster.volumes;
  el.innerHTML = `<div style="position:absolute;inset:0 46% 0 0" id="sun"></div>
    <div style="position:absolute;inset:0 0 0 54%;overflow:auto;padding-top:12px" id="sun-table"></div>
    <div class="note">Every host's real disks (node-exporter, live) with the cluster's claims on them, by namespace. Click a ring to zoom in, the centre to zoom out. Claim sizes are what was asked for: local-path doesn't enforce them.</div>`;
  const box = el.querySelector("#sun"), W = box.clientWidth, H = box.clientHeight, R = Math.min(W, H) / 2 - 20;
  const data = storageTree();
  if (!data.children.length) { box.innerHTML = `<div id="empty">No disks in the feed (Prometheus unreadable?).</div>`; }
  else {
    const h = d3.hierarchy(data).sum((d) => d.value || 0).sort((a, b) => b.value - a.value);
    const root = d3.partition().size([2 * Math.PI, h.height + 1])(h);
    root.each((d) => (d.current = d));
    const fill = (d) => {
      const k = d.data.kind;
      if (k === "free") return COLOR.raised;
      if (k === "used") return COLOR.edge;
      if (k === "claim") return d.data.v.phase === "Released" ? COLOR.err : hashColor(d.data.v.ns || "x");
      if (k === "ns") return hashColor(d.data.name);
      if (k === "disk") return COLOR.slate;
      return COLOR.blue;
    };
    const arc = d3.arc().startAngle((d) => d.x0).endAngle((d) => d.x1).padAngle((d) => Math.min((d.x1 - d.x0) / 2, 0.004))
      .padRadius(R / 2).innerRadius((d) => (d.y0 * R) / 4).outerRadius((d) => Math.max((d.y0 * R) / 4, (d.y1 * R) / 4 - 2));
    const svg = d3.select(box).append("svg").attr("viewBox", [-W / 2, -H / 2, W, H]);
    defs(svg);
    const visible = (d) => d.y1 <= 4 && d.y0 >= 1 && d.x1 > d.x0;
    const path = svg.append("g").selectAll("path").data(root.descendants().slice(1)).join("path")
      .attr("fill", fill).attr("fill-opacity", (d) => (visible(d.current) ? (d.children ? 0.75 : 0.9) : 0))
      .attr("stroke", COLOR.void).attr("stroke-width", 0.6).attr("d", (d) => arc(d.current)).attr("cursor", "pointer")
      .attr("pointer-events", (d) => (visible(d.current) ? "auto" : "none"))
      .on("click", (ev, d) => (d.data.kind === "claim" ? show(`pvc:${d.data.v.id}`) : zoom(d)))
      .on("mousemove", (ev, d) => tip(ev, sunTip(d))).on("mouseout", untip);
    const labels = svg.append("g").attr("pointer-events", "none").attr("text-anchor", "middle").selectAll("text")
      .data(root.descendants().slice(1)).join("text").attr("font-size", 11).attr("fill", COLOR.text)
      .attr("fill-opacity", (d) => +labelVisible(d.current)).attr("transform", (d) => labelTransform(d.current))
      .text((d) => { if (d.data.kind === "free" || d.data.kind === "used") return ""; const n = d.data.kind === "claim" ? pretty(d.data.name) : d.data.name; return n.length > 16 ? `${n.slice(0, 15)}~` : n; });
    const centre = svg.append("g").attr("cursor", "pointer").on("click", () => zoom(focusNode.parent || root));
    centre.append("circle").attr("r", R / 4 - 4).attr("fill", COLOR.panel).attr("stroke", COLOR.blue).attr("class", "glow");
    const ct = centre.append("text").attr("text-anchor", "middle").attr("fill", COLOR.blue);
    let focusNode = root;
    function centreText(p) {
      const disks = p.leaves().filter((l) => l.data.kind === "free");
      const free = d3.sum(disks, (l) => l.value), all = p.value;
      ct.selectAll("tspan").data([p.data.name.toUpperCase(), `${bytes(all - free)} used`, `of ${bytes(all)}`]).join("tspan")
        .attr("x", 0).attr("dy", (d, i) => (i ? "1.3em" : "-0.4em")).attr("font-size", (d, i) => (i ? 12 : 15))
        .attr("fill", (d, i) => (i ? COLOR.text : COLOR.blue)).text((d) => d);
    }
    centreText(root);
    function zoom(p) {
      if (!p.children) return;
      focusNode = p; centreText(p);
      root.each((d) => (d.target = {
        x0: Math.max(0, Math.min(1, (d.x0 - p.x0) / (p.x1 - p.x0))) * 2 * Math.PI,
        x1: Math.max(0, Math.min(1, (d.x1 - p.x0) / (p.x1 - p.x0))) * 2 * Math.PI,
        y0: Math.max(0, d.y0 - p.depth), y1: Math.max(0, d.y1 - p.depth),
      }));
      const t = svg.transition().duration(650);
      path.transition(t).tween("data", (d) => { const i = d3.interpolate(d.current, d.target); return (tt) => (d.current = i(tt)); })
        .filter(function (d) { return +this.getAttribute("fill-opacity") || visible(d.target); })
        .attr("fill-opacity", (d) => (visible(d.target) ? (d.children ? 0.75 : 0.9) : 0))
        .attr("pointer-events", (d) => (visible(d.target) ? "auto" : "none")).attrTween("d", (d) => () => arc(d.current));
      labels.filter(function (d) { return +this.getAttribute("fill-opacity") || labelVisible(d.target); }).transition(t)
        .attr("fill-opacity", (d) => +labelVisible(d.target)).attrTween("transform", (d) => () => labelTransform(d.current));
    }
    function labelVisible(d) { return d.y1 <= 4 && d.y0 >= 1 && (d.y1 - d.y0) * (d.x1 - d.x0) > 0.06; }
    function labelTransform(d) {
      const x = (((d.x0 + d.x1) / 2) * 180) / Math.PI, y = ((d.y0 + d.y1) / 2) * (R / 4);
      return `rotate(${x - 90}) translate(${y},0) rotate(${x < 180 ? 0 : 180})`;
    }
  }
  const rows = d3.sort(vols, (v) => v.node || "", (v) => v.id);
  el.querySelector("#sun-table").innerHTML = `<table><tr><th>claim</th><th>size</th><th>node</th><th>reclaim</th><th>state</th><th>used by</th></tr>
    ${rows.map((v) => `<tr><td style="white-space:normal">${go(`pvc:${v.id}`, `${v.ns || "-"}/${pretty(v.name)}`)}</td><td>${bytes(v.size)}</td><td>${esc(v.node)}</td>
      <td class="${v.reclaim === "Retain" ? "ok" : "warn"}">${esc(v.reclaim)}</td><td class="${v.phase === "Bound" ? "ok" : "err"}">${esc(v.phase)}</td>
      <td>${v.workloads.map((w) => go(`wl:${w}`, w.split("/")[1])).join(", ")}</td></tr>`).join("")}</table>`;
}

function sunTip(d) {
  const k = d.data.kind;
  if (k === "claim") return `<b>${esc(d.data.v.id)}</b><br>${bytes(d.data.v.size)} asked, ${esc(d.data.v.reclaim)}, ${esc(d.data.v.phase)}`;
  if (k === "disk") { const x = d.data.disk; return `<b>${esc(x.host)} ${esc(x.mounts.join(", "))}</b><br>${esc(x.device)} ${esc(x.fstype)}<br>${bytes(x.size - x.free)} used of ${bytes(x.size)}`; }
  return `<b>${esc(d.data.name)}</b> ${bytes(d.value)}`;
}

// --- view 5: placement ----------------------------------------------------------

function buildPlacement(el) {
  const ix = S.ix, nodes = d3.sort(S.cluster.nodes, (n) => (n.roles.includes("control-plane") ? 0 : 1), (n) => n.id);
  el.innerHTML = `<div class="bar"><span class="label">size by</span><button class="chip on" data-by="mem">memory asked</button><button class="chip" data-by="cpu">cpu asked</button><button class="chip" data-by="one">one each</button></div>
    <div class="scroll"><div class="placement"></div></div>
    <div class="note">Every pod on every node, sized by what it asks for (a pod that asks nothing still gets a tile). Bars: requests against what the node offers. Click a pod for its workload.</div>`;
  const wrap = el.querySelector(".placement");
  let by = "mem";
  function render() {
    wrap.innerHTML = "";
    for (const n of nodes) {
      const pods = ix.podsOn.get(n.id) || [], cpu = d3.sum(pods, (p) => p.cpu), mem = d3.sum(pods, (p) => p.mem);
      const col = document.createElement("div");
      col.className = "nodecol";
      col.innerHTML = `<h4><span class="${n.ready ? "ok" : "err"}">&#9632;</span> ${esc(n.id)}</h4>
        <div class="dim" style="font-size:12px">${esc(n.arch)} &middot; ${esc(n.version)} &middot; ${pods.length} pods</div>
        <div class="tags">${n.roles.map((r) => `<span class="tag">${esc(r)}</span>`).join("")}${n.taints.map((t) => `<span class="tag t" title="${esc(t)}">${esc(t.split("=")[0].replace("node-role.kubernetes.io/", ""))}</span>`).join("")}
        ${Object.keys(n.labels).map((l) => `<span class="tag">${esc(l.replace("chuck.io/", ""))}</span>`).join("")}${n.ready ? "" : `<span class="tag bad">not ready</span>`}</div>
        ${meter(cpu, n.cpu, `cpu ${cores(cpu)} / ${cores(n.cpu)}`)}${meter(mem, n.mem, `mem ${bytes(mem)} / ${bytes(n.mem)}`)}`;
      wrap.append(col);
      col._pods = pods;
    }
    for (const col of wrap.children) {
      const pods = col._pods;
      const Wc = col.clientWidth - 20, Hc = Math.max(260, Math.min(620, 120 + pods.length * 18));
      const tree = d3.treemap().size([Wc, Hc]).paddingInner(2).round(true)(
        d3.hierarchy({ children: pods }).sum((p) => (by === "one" ? 1 : by === "cpu" ? Math.max(p.cpu, 0.01) : Math.max(p.mem, 16 * 2 ** 20)))
          .sort((a, b) => b.value - a.value));
      const svg = d3.select(col).append("svg").attr("viewBox", [0, 0, Wc, Hc]);
      const cell = svg.selectAll("g").data(tree.leaves()).join("g").attr("transform", (d) => `translate(${d.x0},${d.y0})`)
        .attr("cursor", "pointer").on("click", (ev, d) => show(`wl:${d.data.workload}`))
        .on("mousemove", (ev, d) => tip(ev, `<b>${esc(d.data.id)}</b><br>${esc(d.data.phase)}${d.data.ready ? "" : ", not ready"}<br>asks ${cores(d.data.cpu)}, ${bytes(d.data.mem)}${d.data.restarts ? `<br>${d.data.restarts} restarts` : ""}`))
        .on("mouseout", untip);
      cell.append("rect").attr("width", (d) => d.x1 - d.x0).attr("height", (d) => d.y1 - d.y0).attr("rx", 2)
        .attr("fill", (d) => hashColor(d.data.ns)).attr("fill-opacity", (d) => (d.data.ready || d.data.phase === "Succeeded" ? 0.28 : 0.08))
        .attr("stroke", (d) => (d.data.ready || d.data.phase === "Succeeded" ? hashColor(d.data.ns) : COLOR.err)).attr("stroke-width", 1)
        .attr("class", (d) => (d.data.ready || d.data.phase === "Succeeded" ? null : "pulse"));
      cell.filter((d) => d.x1 - d.x0 > 46 && d.y1 - d.y0 > 16).append("text").attr("x", 4).attr("y", 13).attr("font-size", 11)
        .text((d) => { const n2 = d.data.name.replace(/-[a-z0-9]{8,10}-[a-z0-9]{5}$|-[a-z0-9]{5}$/, ""); const max = Math.floor((d.x1 - d.x0 - 6) / 6.2); return n2.length > max ? `${n2.slice(0, max - 1)}~` : n2; });
    }
  }
  el.querySelector(".bar").onclick = (ev) => {
    const b = ev.target.closest("button"); if (!b) return;
    by = b.dataset.by; el.querySelectorAll(".bar .chip").forEach((x) => x.classList.toggle("on", x === b)); render();
  };
  render();
}

// --- view 6: routes -------------------------------------------------------------

function routeTree() {
  const ix = S.ix, c = S.cluster;
  const wlNode = (w) => ({ name: label(`wl:${w}`), wl: w, id: `wl:${w}`, kind: "wl", children: (ix.wl.get(w)?.nodes || []).map((n) => ({ name: n, id: `host:${n}`, kind: "node" })) });
  const traefik = { name: "traefik", id: "wl:kube-system/traefik", kind: "proxy", children: [] };
  for (const r of d3.sort(c.routes, (r) => r.host)) {
    traefik.children.push({ name: r.host.replace(".brick.nozdormu.cloud", ""), id: `route:${r.host}`, kind: "route", via: r.via,
      children: r.services.flatMap((s) => (ix.svc.get(s)?.workloads || []).map((w) => ({ ...wlNode(w), via: `service ${s}` }))) });
  }
  const caddy = { name: "front door .221 (caddy)", id: "wl:front-door/caddy", kind: "proxy", children: [traefik] };
  for (const r of S.topo.caddy_routes || []) {
    const to = resolve(r.to);
    caddy.children.push({ name: r.host.replace(".brick.nozdormu.cloud", "").replace("brick.nozdormu.cloud", "(catalog)"), id: `route:${r.host}`, kind: "route", via: r.via,
      children: [{ name: r.via === "static" ? `static: ${r.note}` : label(to), id: to, kind: r.via === "static" ? "static" : "host" }] });
  }
  return { name: "phones, laptop", id: "host:phones", kind: "client", children: [{ name: "router DNS", id: "host:router", kind: "dns", children: [caddy] }] };
}

function buildRoutes(el) {
  el.innerHTML = `<div class="note">Every name the front door answers: the router's DNS sends it to .221, Caddy either serves it, passes it off the cluster, or hands it to Traefik, which picks the service by name. Right to left is a request's way in; the last column is the node it lands on.</div>`;
  const W = el.clientWidth, H = el.clientHeight;
  const root = d3.hierarchy(routeTree());
  d3.tree().size([H - 70, W - 240]).separation((a, b) => (a.parent === b.parent ? 1 : 1.4))(root);
  const svg = d3.select(el).append("svg");
  defs(svg);
  const base = "translate(90,20)";
  const g = svg.append("g").attr("transform", base);
  svg.call(d3.zoom().scaleExtent([0.4, 3]).on("zoom", (ev) => g.attr("transform", `${ev.transform} ${base}`)));
  g.append("g").attr("fill", "none").selectAll("path").data(root.links()).join("path")
    .attr("d", d3.linkHorizontal().x((d) => d.y).y((d) => d.x))
    .attr("stroke", (d) => (d.target.data.kind === "node" ? COLOR.edge : d.target.data.kind === "route" ? COLOR.cyan : COLOR.blue))
    .attr("stroke-opacity", 0.7).attr("stroke-width", 1.3)
    .attr("class", (d) => (d.target.depth <= 3 ? "flowing" : null));
  const color = (d) => {
    const k = d.data.kind;
    if (k === "wl") { const h = healthOf(S.ix.wl.get(d.data.wl)); return HEALTH[h]; }
    return { client: COLOR.text, dns: COLOR.cyan, proxy: COLOR.violet, route: COLOR.cyan, svc: COLOR.slate, node: COLOR.blue, static: COLOR.violet, host: COLOR.warn }[k] || COLOR.text;
  };
  const n = g.append("g").selectAll("g").data(root.descendants()).join("g").attr("transform", (d) => `translate(${d.y},${d.x})`)
    .attr("cursor", "pointer").on("click", (ev, d) => show(d.data.id))
    .on("mousemove", (ev, d) => tip(ev, `<b>${esc(d.data.kind)}</b> ${esc(d.data.id.replace(/^\w+:/, ""))}${d.data.via ? `<br>via ${esc(d.data.via)}` : ""}`)).on("mouseout", untip);
  n.append("circle").attr("r", (d) => (d.data.kind === "proxy" ? 7 : 4.5)).attr("fill", COLOR.void).attr("stroke", color).attr("stroke-width", 2).attr("class", (d) => (d.data.kind === "proxy" ? "glow" : null));
  n.append("text").attr("x", (d) => (d.children ? -9 : 9)).attr("dy", "0.32em").attr("text-anchor", (d) => (d.children ? "end" : "start"))
    .attr("font-size", 12).attr("fill", color).text((d) => d.data.name)
    .clone(true).lower().attr("stroke", COLOR.void).attr("stroke-width", 4);
}

// --- wiring -------------------------------------------------------------------

const BUILDERS = { topology: buildTopology, deps: buildDeps, flow: buildFlow, storage: buildStorage, placement: buildPlacement, routes: buildRoutes };

function view(name) {
  if (!BUILDERS[name]) name = "topology";
  S.view = name;
  document.querySelectorAll("#tabs button").forEach((b) => b.classList.toggle("on", b.dataset.view === name));
  document.querySelectorAll(".view").forEach((v) => v.classList.toggle("on", v.id === `v-${name}`));
  if (!S.built[name]) {
    const el = $(`#v-${name}`);
    el.innerHTML = "";
    BUILDERS[name](el);
    S.built[name] = true;
  }
  if (location.hash !== `#${name}`) history.replaceState(null, "", `#${name}`);
}

function wire() {
  $("#tabs").onclick = (ev) => { const b = ev.target.closest("button"); if (b) view(b.dataset.view); };
  $("#panel .x").onclick = closePanel;
  document.addEventListener("keydown", (ev) => {
    if (ev.target.matches("input")) return;
    if (ev.key === "Escape") closePanel();
    const i = "123456".indexOf(ev.key);
    if (i >= 0) view(Object.keys(BUILDERS)[i]);
  });
  // Links inside the panel: to another thing, or to a flow.
  $("#panel").addEventListener("click", (ev) => {
    const t = ev.target.closest("[data-go],[data-flow]");
    if (!t) return;
    if (t.dataset.flow) { view("flow"); S.flowOpen?.(t.dataset.flow); return; }
    show(t.dataset.go);
    if (S.view === "deps") S.depsFocus?.(t.dataset.go);
  });
  document.addEventListener("click", (ev) => {
    const t = ev.target.closest("#sun-table [data-go]");
    if (t) show(t.dataset.go);
  });
  let timer;
  addEventListener("resize", () => {
    clearTimeout(timer);
    timer = setTimeout(() => { S.built = {}; view(S.view); }, 250);
  });
  addEventListener("hashchange", () => view(location.hash.slice(1)));
}

load().then(() => { wire(); view(location.hash.slice(1) || "topology"); })
  .catch((e) => { document.body.insertAdjacentHTML("beforeend", `<div id="empty" style="z-index:200">The page couldn't load: ${esc(e.message)}</div>`); });
