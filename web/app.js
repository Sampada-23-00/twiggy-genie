// Twiggy Genie web client. All server data is rendered with textContent (never innerHTML).
const $ = (s) => document.querySelector(s);
let token = localStorage.getItem("twiggy_token");
let speakOn = false;
let busy = false;
let trackAbort = null;

function el(tag, attrs = {}, ...kids) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (k === "class") n.className = v; else if (k === "text") n.textContent = v; else n.setAttribute(k, v);
  }
  for (const k of kids.flat()) if (k != null) n.append(k instanceof Node ? k : document.createTextNode(String(k)));
  return n;
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    ...opts,
    headers: { "content-type": "application/json", ...(token ? { authorization: `Bearer ${token}` } : {}), ...(opts.headers || {}) },
  });
  if (res.status === 401 && token) { logout(); throw new Error("Session expired"); }
  const body = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) throw new Error(body?.message || body?.detail?.[0]?.msg || body?.detail || res.statusText);
  return body;
}

// Reads a text/event-stream response from fetch (lets us send the Authorization header).
async function readSSE(res, onEvent) {
  const reader = res.body.getReader();
  const dec = new TextDecoder();
  let buf = "";
  for (;;) {
    const { value, done } = await reader.read();
    if (done) break;
    buf += dec.decode(value, { stream: true });
    let i;
    while ((i = buf.indexOf("\n\n")) >= 0) {
      const raw = buf.slice(0, i); buf = buf.slice(i + 2);
      const data = raw.split("\n").filter((l) => l.startsWith("data:")).map((l) => l.slice(5).trim()).join("\n");
      if (data) { try { onEvent(JSON.parse(data)); } catch { /* ignore */ } }
    }
  }
}

// ---------------------------------------------------------------- auth
document.querySelectorAll(".tab").forEach((t) => t.addEventListener("click", () => {
  document.querySelectorAll(".tab").forEach((x) => x.classList.toggle("active", x === t));
  $("#login-form").classList.toggle("hidden", t.dataset.tab !== "login");
  $("#signup-form").classList.toggle("hidden", t.dataset.tab !== "signup");
  $("#auth-error").textContent = "";
}));

$("#login-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  try {
    const r = await api("/api/auth/login", { method: "POST", body: JSON.stringify({ email: f.get("email"), password: f.get("password") }) });
    setToken(r.token); start();
  } catch (err) { $("#auth-error").textContent = err.message; }
});

$("#signup-form").addEventListener("submit", async (e) => {
  e.preventDefault();
  const f = new FormData(e.target);
  const allergens = [...e.target.querySelectorAll(".allergens input:checked")].map((x) => x.value);
  const body = {
    email: f.get("email"), password: f.get("password"), name: f.get("name") || null, city: f.get("city"),
    address: f.get("address") || null, diet: f.get("diet"), budget: Number(f.get("budget")) || 500, allergens,
  };
  try { const r = await api("/api/auth/signup", { method: "POST", body: JSON.stringify(body) }); setToken(r.token); start(); }
  catch (err) { $("#auth-error").textContent = err.message; }
});

function setToken(t) { token = t; localStorage.setItem("twiggy_token", t); }
async function logout() {
  try { if (token) await fetch("/api/auth/logout", { method: "POST", headers: { authorization: `Bearer ${token}` } }); } catch {}
  token = null; localStorage.removeItem("twiggy_token"); location.reload();
}
$("#logout").addEventListener("click", logout);

$("#mcp-btn").addEventListener("click", async () => {
  const r = await api("/api/auth/mcp-token", { method: "POST" });
  const cfg = { mcpServers: { twiggy: { command: "npx", args: ["-y", "mcp-remote", r.mcp_url, "--header", `Authorization: Bearer ${r.token}`] } } };
  $("#mcp-out").textContent = `URL: ${r.mcp_url}\nBearer token: ${r.token}\n\nClaude Desktop config:\n${JSON.stringify(cfg, null, 2)}`;
  $("#mcp-out").classList.remove("hidden");
});

// ---------------------------------------------------------------- app
async function start() {
  try {
    const p = await api("/api/me");
    $("#auth").classList.add("hidden"); $("#app").classList.remove("hidden");
    $("#who").textContent = p.email;
    renderProfile(p);
    renderCart(await api("/api/cart"));
    const orders = await api("/api/orders");
    const live = orders.find((o) => !["DELIVERED", "CANCELLED"].includes(o.status));
    if (live) followOrder(live.order_id);
    if (!$("#messages").children.length) {
      const usual = await api("/api/usual");
      botMessage(usual.restaurant_name
        ? `Hi! I'm Genie. Want your usual from ${usual.restaurant_name}, or something new?`
        : "Hi! I'm Genie. Tell me what you feel like eating, your budget, and how soon you want it.");
    }
  } catch { $("#auth").classList.remove("hidden"); $("#app").classList.add("hidden"); }
}

function renderProfile(p) {
  const box = $("#profile"); box.replaceChildren();
  box.append(
    el("div", { text: `${p.name || "You"} · ${p.city}` }),
    el("div", { text: `Diet: ${p.diet}` }),
    el("div", { text: `Allergens: ${p.allergens.length ? p.allergens.join(", ") : "none"}` }),
    el("div", { text: `Budget: Rs ${p.budget}` }),
  );
}

function renderCart(c) {
  const box = $("#cart"); box.replaceChildren();
  if (!c || !c.items || !c.items.length) { box.textContent = "Empty"; box.className = "muted"; return; }
  box.className = "";
  box.append(el("div", { class: "muted", text: c.restaurant_name }));
  for (const l of c.items) {
    box.append(el("div", { class: "line" }, el("span", {}, `${l.quantity} × ${l.name} `, el("small", { text: `spice ${l.spice_level}/5` })), el("span", { text: `Rs ${l.line_total}` })));
  }
  box.append(el("div", { class: "line total" }, el("span", { text: "Subtotal" }), el("span", { text: `Rs ${c.subtotal}` })));
}

function renderPreview(p) {
  const box = $("#preview"); box.replaceChildren();
  if (!p) { $("#preview-card").classList.add("hidden"); return; }
  box.append(el("div", { class: "muted", text: p.restaurant_name }));
  for (const l of p.items) box.append(el("div", { class: "line" }, el("span", { text: `${l.quantity} × ${l.name}` }), el("span", { text: `Rs ${l.line_total}` })));
  box.append(el("div", { class: "line" }, el("small", { text: "Delivery + platform fee" }), el("small", { text: `Rs ${p.delivery_fee + p.platform_fee}` })));
  box.append(el("div", { class: "line total" }, el("span", { text: "Total" }), el("span", { text: `Rs ${p.total}` })));
  box.append(el("div", { class: "muted", text: `ETA ~${p.eta_minutes} min · ${p.delivery_address}` }));
  if (p.requires_reconfirmation) box.append(el("div", { class: "warn", text: p.high_value ? "Above Rs 2,000: you'll be asked to confirm twice." : `Over your Rs ${p.budget} budget: you'll be asked to confirm twice.` }));
  $("#preview-card").classList.remove("hidden");
}

const STEPS = ["PLACED", "ACCEPTED", "PREPARING", "OUT_FOR_DELIVERY", "DELIVERED"];
function renderTrack(o) {
  const box = $("#track"); box.replaceChildren();
  box.append(el("div", {}, el("b", { text: o.order_id }), ` · ${o.restaurant_name}`));
  box.append(el("div", { class: "muted", text: `Rs ${o.total}${o.minutes_remaining ? ` · ~${o.minutes_remaining} min left` : ""}` }));
  const reached = new Set(o.timeline.map((t) => t.status));
  const ul = el("ul", { class: "steps" });
  for (const s of STEPS) ul.append(el("li", { class: reached.has(s) ? "done" : "", text: s.replaceAll("_", " ").toLowerCase() }));
  if (reached.has("CANCELLED")) ul.append(el("li", { class: "cancel", text: "cancelled" }));
  box.append(ul);
  if (o.cancellable) {
    const b = el("button", { class: "btn small", text: "Cancel order" });
    b.addEventListener("click", () => send(`cancel order ${o.order_id}`));
    box.append(b);
  }
  $("#track-card").classList.remove("hidden");
}

async function followOrder(orderId) {
  if (trackAbort) trackAbort.abort();
  trackAbort = new AbortController();
  try {
    const res = await fetch(`/api/orders/${encodeURIComponent(orderId)}/stream`, { headers: { authorization: `Bearer ${token}` }, signal: trackAbort.signal });
    let last = null;
    await readSSE(res, (o) => {
      renderTrack(o);
      if (last && o.status !== last) botMessage(`Update: order ${o.order_id} is now ${o.status.replaceAll("_", " ").toLowerCase()}.`);
      last = o.status;
    });
  } catch { /* aborted */ }
}

// ---------------------------------------------------------------- chat
function botMessage(text) {
  const m = el("div", { class: "msg bot", text });
  $("#messages").append(m); scrollDown(); maybeSpeak(text); return m;
}
function scrollDown() { const m = $("#messages"); m.scrollTop = m.scrollHeight; }

async function send(text) {
  text = text.trim();
  if (!text || busy) return;
  busy = true; $("#send").disabled = true; $("#input").value = "";
  $("#messages").append(el("div", { class: "msg user", text }));
  const trace = el("div", { class: "trace" });
  $("#messages").append(trace);
  let bubble = null, reply = "";
  const calls = {};
  scrollDown();
  try {
    const res = await fetch("/api/chat", { method: "POST", headers: { "content-type": "application/json", authorization: `Bearer ${token}` }, body: JSON.stringify({ message: text }) });
    if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || res.statusText);
    await readSSE(res, (ev) => {
      if (ev.type === "text") {
        if (!bubble) { bubble = el("div", { class: "msg bot" }); $("#messages").append(bubble); }
        reply += ev.delta; bubble.textContent = reply; scrollDown();
      } else if (ev.type === "tool_call") {
        const d = el("details", {}, el("summary", { text: `⚙ ${ev.name}(${JSON.stringify(ev.args)})` }));
        calls[ev.id] = d; trace.append(d); scrollDown();
      } else if (ev.type === "tool_result") {
        const d = calls[ev.id];
        if (d) {
          d.querySelector("summary").append(el("span", { class: ev.ok ? "ok" : "bad", text: `  → ${ev.summary} (${ev.ms} ms)` }));
          d.append(el("pre", { text: ev.ok ? JSON.stringify(ev.data, null, 2) : ev.summary }));
        }
      } else if (ev.type === "cart") renderCart(ev.cart);
      else if (ev.type === "preview") renderPreview(ev.preview);
      else if (ev.type === "order") {
        renderPreview(null);
        if (ev.order.order_id && ev.order.status === "PLACED") followOrder(ev.order.order_id);
        else if (ev.order.timeline) renderTrack(ev.order);
      } else if (ev.type === "meta") {
        if (bubble) bubble.append(el("span", { class: "meta", text: `${ev.planner} planner · ${ev.tool_calls} tool calls · ${ev.latency_ms} ms${ev.cost_usd ? ` · $${ev.cost_usd}` : ""}` }));
        if (!["awaiting_confirm", "awaiting_reconfirm"].includes(ev.phase)) renderPreview(null);
      } else if (ev.type === "error") botMessage(`Something went wrong: ${ev.message}`);
    });
    if (reply) maybeSpeak(reply);
  } catch (err) { botMessage(`Something went wrong: ${err.message}`); }
  busy = false; $("#send").disabled = false; $("#input").focus();
}

$("#composer").addEventListener("submit", (e) => { e.preventDefault(); send($("#input").value); });
document.querySelectorAll(".chip").forEach((c) => c.addEventListener("click", () => send(c.textContent)));
$("#yes").addEventListener("click", () => send("yes"));
$("#no").addEventListener("click", () => send("no"));

// ---------------------------------------------------------------- voice (bonus)
const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
if (!SR) $("#mic").classList.add("hidden");
$("#mic").addEventListener("click", () => {
  const rec = new SR(); rec.lang = "en-IN"; rec.interimResults = false;
  $("#mic").classList.add("on");
  rec.onresult = (e) => send(e.results[0][0].transcript);
  rec.onend = () => $("#mic").classList.remove("on");
  rec.start();
});
$("#speak").addEventListener("click", () => { speakOn = !speakOn; $("#speak").classList.toggle("on", speakOn); if (!speakOn) speechSynthesis.cancel(); });
function maybeSpeak(text) {
  if (!speakOn || !window.speechSynthesis) return;
  const u = new SpeechSynthesisUtterance(text.replace(/Rs /g, "rupees ").slice(0, 400)); u.lang = "en-IN";
  speechSynthesis.cancel(); speechSynthesis.speak(u);
}

if (token) start(); else $("#auth").classList.remove("hidden");
