const CATEGORY_LABELS = {
  semester: "學期回顧",
  yearly: "年記",
  monthly: "月記",
  weekly: "週記",
  diary: "日記",
};

const API_BASE = "/api/journal";
const LOCAL_FALLBACK_KEY = "chijiun_journal_local_entries";

function escapeHtml(str) {
  return String(str)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function renderMarkdown(md) {
  const lines = String(md || "").replace(/\r\n/g, "\n").split("\n");
  const out = [];
  let inList = false;

  const inline = (s) =>
    escapeHtml(s)
      .replace(/`([^`]+)`/g, "<code>$1</code>")
      .replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>")
      .replace(/\*([^*]+)\*/g, "<em>$1</em>");

  for (const rawLine of lines) {
    const line = rawLine.trimEnd();
    if (/^[-*]\s+/.test(line)) {
      if (!inList) {
        out.push("<ul>");
        inList = true;
      }
      out.push(`<li>${inline(line.replace(/^[-*]\s+/, ""))}</li>`);
      continue;
    }
    if (inList) {
      out.push("</ul>");
      inList = false;
    }
    if (!line.trim()) continue;
    if (line.startsWith("### ")) {
      out.push(`<h3>${inline(line.slice(4))}</h3>`);
    } else if (line.startsWith("## ")) {
      out.push(`<h3>${inline(line.slice(3))}</h3>`);
    } else if (line.startsWith("> ")) {
      out.push(`<blockquote>${inline(line.slice(2))}</blockquote>`);
    } else {
      out.push(`<p>${inline(line)}</p>`);
    }
  }
  if (inList) out.push("</ul>");
  return out.join("\n");
}

async function fetchEntries() {
  try {
    const res = await fetch(API_BASE, { headers: { Accept: "application/json" } });
    if (res.ok) {
      const data = await res.json();
      if (Array.isArray(data.entries)) {
        return { entries: data.entries, source: "cloud" };
      }
    }
  } catch {
  }
  try {
    const local = JSON.parse(localStorage.getItem(LOCAL_FALLBACK_KEY) || "[]");
    return { entries: Array.isArray(local) ? local : [], source: "local" };
  } catch {
    return { entries: [], source: "local" };
  }
}

function saveLocalEntries(entries) {
  try {
    localStorage.setItem(LOCAL_FALLBACK_KEY, JSON.stringify(entries));
  } catch {}
}
