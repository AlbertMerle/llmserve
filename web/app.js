const STORAGE_KEY = "llmserve-talk-settings";

const logEl = document.getElementById("log");
const statusEl = document.getElementById("status");
const inputEl = document.getElementById("input");
const sendBtn = document.getElementById("sendBtn");
const micBtn = document.getElementById("micBtn");
const speakRepliesEl = document.getElementById("speakReplies");
const settingsBtn = document.getElementById("settingsBtn");
const settingsPanel = document.getElementById("settingsPanel");
const serverHostEl = document.getElementById("serverHost");
const serverApiKeyEl = document.getElementById("serverApiKey");
const closeSettingsBtn = document.getElementById("closeSettingsBtn");
const clearSettingsBtn = document.getElementById("clearSettingsBtn");

/** @type {{ role: string, content: string }[]} */
const messages = [];

let services = { llm: "", whisper: "", piper: "", host: "" };
let busy = false;
let mediaRecorder = null;
let recordChunks = [];
let statusRefreshTimer = null;
let settingsOpen = false;

function defaultSettings() {
  return { host: "", apiKey: "", speakReplies: true };
}

function loadSettings() {
  try {
    const raw = localStorage.getItem(STORAGE_KEY);
    if (!raw) return defaultSettings();
    const obj = JSON.parse(raw);
    const d = defaultSettings();
    return {
      host: typeof obj.host === "string" ? obj.host : d.host,
      apiKey: typeof obj.apiKey === "string" ? obj.apiKey : d.apiKey,
      speakReplies: typeof obj.speakReplies === "boolean" ? obj.speakReplies : d.speakReplies,
    };
  } catch {
    return defaultSettings();
  }
}

/** Write through to localStorage immediately (survives tab close / refresh). */
function persistSettings(partial) {
  const next = { ...loadSettings(), ...partial };
  localStorage.setItem(STORAGE_KEY, JSON.stringify(next));
  return next;
}

function persistFromForm() {
  return persistSettings({
    host: serverHostEl.value.trim(),
    apiKey: serverApiKeyEl.value,
    speakReplies: speakRepliesEl.checked,
  });
}

function apiHeaders(extra = {}) {
  const { host, apiKey } = loadSettings();
  const h = { ...extra };
  if (host.trim()) {
    h["X-Llmserve-Host"] = host.trim();
  }
  h["X-Llmserve-Api-Key"] = apiKey;
  return h;
}

function appendMsg(role, text) {
  const div = document.createElement("div");
  div.className = `msg ${role}`;
  div.textContent = text;
  logEl.appendChild(div);
  logEl.scrollTop = logEl.scrollHeight;
}

function setStatus(html, kind = "") {
  statusEl.className = `status ${kind}`;
  statusEl.innerHTML = html;
}

function setSettingsOpen(open) {
  settingsOpen = !!open;
  settingsPanel.hidden = !settingsOpen;
  settingsPanel.classList.toggle("hidden", !settingsOpen);
  settingsBtn.setAttribute("aria-expanded", settingsOpen ? "true" : "false");
  if (!settingsOpen) {
    persistFromForm();
  }
}

function scheduleStatusRefresh() {
  if (statusRefreshTimer) clearTimeout(statusRefreshTimer);
  statusRefreshTimer = setTimeout(() => {
    statusRefreshTimer = null;
    refreshStatus();
  }, 350);
}

function applySettingsToForm() {
  const { host, apiKey, speakReplies } = loadSettings();
  serverHostEl.value = host;
  serverApiKeyEl.value = apiKey;
  speakRepliesEl.checked = speakReplies;
}

async function refreshStatus() {
  try {
    const res = await fetch("/api/status", { headers: apiHeaders() });
    const data = await res.json();
    services = data;
    const { host } = loadSettings();
    const target = (host.trim() || data.host || data.default_host || "server").replace(
      /^https?:\/\//,
      ""
    );
    const parts = [];
    parts.push(`<span>${target}</span>`);
    parts.push(data.llm ? `<span>LLM ✓</span>` : `<span>LLM ✗</span>`);
    parts.push(data.whisper ? `<span>Whisper ✓</span>` : `<span>Whisper ✗</span>`);
    parts.push(data.piper ? `<span>Piper ✓</span>` : `<span>Piper ✗</span>`);
    const kind = data.llm ? "ok" : "warn";
    setStatus(parts.join(" · "), kind);
    micBtn.disabled = !data.whisper || busy;
    if (!data.llm && !host.trim() && data.default_host) {
      serverHostEl.placeholder = data.default_host;
    }
  } catch {
    setStatus("Could not reach talk server", "warn");
  }
}

async function playTts(text) {
  if (!services.piper || !speakRepliesEl.checked) return;
  const res = await fetch("/api/tts", {
    method: "POST",
    headers: apiHeaders({ "Content-Type": "application/json" }),
    body: JSON.stringify({ text }),
  });
  if (!res.ok) return;
  const blob = await res.blob();
  const url = URL.createObjectURL(blob);
  const audio = new Audio(url);
  await audio.play().catch(() => {});
  audio.onended = () => URL.revokeObjectURL(url);
}

async function sendChat(userText) {
  const text = userText.trim();
  if (!text || busy) return;
  busy = true;
  sendBtn.disabled = true;
  micBtn.disabled = true;

  messages.push({ role: "user", content: text });
  appendMsg("user", text);
  inputEl.value = "";

  try {
    const res = await fetch("/api/chat", {
      method: "POST",
      headers: apiHeaders({ "Content-Type": "application/json" }),
      body: JSON.stringify({ messages, stream: false }),
    });
    const data = await res.json();
    if (!res.ok) {
      const err = data.error || data.message || JSON.stringify(data);
      appendMsg("system", `Error: ${err}`);
      return;
    }
    const reply =
      data.choices?.[0]?.message?.content ??
      data.choices?.[0]?.text ??
      "(empty reply)";
    messages.push({ role: "assistant", content: reply });
    appendMsg("assistant", reply);
    await playTts(reply);
  } catch (e) {
    appendMsg("system", `Network error: ${e.message}`);
  } finally {
    busy = false;
    sendBtn.disabled = false;
    await refreshStatus();
  }
}

async function transcribeBlob(blob, mimeType) {
  const res = await fetch("/api/stt", {
    method: "POST",
    headers: apiHeaders({ "Content-Type": mimeType || blob.type || "audio/webm" }),
    body: blob,
  });
  const data = await res.json();
  if (!res.ok) throw new Error(data.error || "STT failed");
  return (data.text || "").trim();
}

async function startRecording() {
  if (!services.whisper || busy) return;
  const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
  recordChunks = [];
  const mime =
    MediaRecorder.isTypeSupported("audio/webm;codecs=opus")
      ? "audio/webm;codecs=opus"
      : "audio/webm";
  mediaRecorder = new MediaRecorder(stream, { mimeType: mime });
  mediaRecorder.ondataavailable = (e) => {
    if (e.data.size) recordChunks.push(e.data);
  };
  mediaRecorder.start();
  micBtn.classList.add("recording");
}

async function stopRecordingAndSend() {
  if (!mediaRecorder || mediaRecorder.state === "inactive") return;
  const rec = mediaRecorder;
  const mime = rec.mimeType;
  await new Promise((resolve) => {
    rec.onstop = resolve;
    rec.stop();
  });
  rec.stream.getTracks().forEach((t) => t.stop());
  micBtn.classList.remove("recording");
  mediaRecorder = null;

  const blob = new Blob(recordChunks, { type: mime });
  recordChunks = [];
  if (!blob.size) return;

  busy = true;
  micBtn.disabled = true;
  appendMsg("system", "Transcribing…");
  try {
    const text = await transcribeBlob(blob, mime.split(";")[0]);
    logEl.removeChild(logEl.lastElementChild);
    if (text) await sendChat(text);
    else appendMsg("system", "No speech detected.");
  } catch (e) {
    logEl.removeChild(logEl.lastElementChild);
    appendMsg("system", e.message);
  } finally {
    busy = false;
    await refreshStatus();
  }
}

function onSettingsFieldChange() {
  persistFromForm();
  scheduleStatusRefresh();
}

settingsBtn.addEventListener("click", (e) => {
  e.stopPropagation();
  setSettingsOpen(!settingsOpen);
});

closeSettingsBtn.addEventListener("click", () => {
  setSettingsOpen(false);
});

clearSettingsBtn.addEventListener("click", async () => {
  persistSettings(defaultSettings());
  applySettingsToForm();
  scheduleStatusRefresh();
});

serverHostEl.addEventListener("input", onSettingsFieldChange);
serverHostEl.addEventListener("change", onSettingsFieldChange);
serverApiKeyEl.addEventListener("input", onSettingsFieldChange);
serverApiKeyEl.addEventListener("change", onSettingsFieldChange);
speakRepliesEl.addEventListener("change", onSettingsFieldChange);

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && settingsOpen) {
    setSettingsOpen(false);
  }
});

document.addEventListener("click", (e) => {
  if (!settingsOpen) return;
  const t = e.target;
  if (settingsPanel.contains(t) || settingsBtn.contains(t)) return;
  setSettingsOpen(false);
});

window.addEventListener("pagehide", () => {
  persistFromForm();
});

window.addEventListener("beforeunload", () => {
  persistFromForm();
});

sendBtn.addEventListener("click", () => sendChat(inputEl.value));
inputEl.addEventListener("keydown", (e) => {
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendChat(inputEl.value);
  }
});

micBtn.addEventListener("mousedown", (e) => {
  e.preventDefault();
  startRecording().catch((err) => appendMsg("system", err.message));
});
micBtn.addEventListener("mouseup", () => stopRecordingAndSend());
micBtn.addEventListener("mouseleave", () => {
  if (mediaRecorder?.state === "recording") stopRecordingAndSend();
});
micBtn.addEventListener("touchstart", (e) => {
  e.preventDefault();
  startRecording().catch((err) => appendMsg("system", err.message));
});
micBtn.addEventListener("touchend", (e) => {
  e.preventDefault();
  stopRecordingAndSend();
});

applySettingsToForm();
setSettingsOpen(false);
refreshStatus();
setInterval(refreshStatus, 15000);

setTimeout(async () => {
  const { host } = loadSettings();
  if (!host.trim()) {
    try {
      const res = await fetch("/api/status", { headers: apiHeaders() });
      const data = await res.json();
      if (!data.llm && settingsPanel.hidden) {
        setSettingsOpen(true);
        appendMsg(
          "system",
          "Set your LLM server IP in Settings (gear icon). Values are saved as you type."
        );
      }
    } catch {
      /* ignore */
    }
  }
}, 800);
