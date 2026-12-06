const ENTRIES_KEY = "journal:entries";
const API_PREFIX = "/api/journal";

function corsHeaders(origin, env) {
  const defaultOrigin = "https://chijiun.com";
  const allowed = (env.ALLOWED_ORIGINS || defaultOrigin)
    .split(",")
    .map((s) => s.trim())
    .filter(Boolean);
  const allowOrigin =
    origin && (allowed.includes(origin) || origin.includes("localhost") || origin.includes("127.0.0.1"))
      ? origin
      : allowed[0] || defaultOrigin;
  return {
    "Access-Control-Allow-Origin": allowOrigin,
    "Access-Control-Allow-Methods": "GET, POST, PUT, DELETE, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type, Authorization",
    "Cache-Control": "no-store",
    "Content-Type": "application/json; charset=utf-8",
  };
}

function json(data, status, headers) {
  return new Response(JSON.stringify(data), { status, headers });
}

function getExpectedPassword(env) {
  return (env.ADMIN_PASSWORD || env.DEFAULT_PASSWORD || "ChiJiun").trim();
}

function isAuthorized(request, env) {
  const auth = request.headers.get("Authorization") || "";
  if (!auth.startsWith("Bearer ")) return false;
  const token = auth.slice(7).trim();
  return token.length > 0 && token === getExpectedPassword(env);
}

async function readEntries(env) {
  if (!env.JOURNAL_KV) return [];
  const raw = await env.JOURNAL_KV.get(ENTRIES_KEY, "json");
  if (!Array.isArray(raw)) return [];
  return raw;
}

async function writeEntries(env, entries) {
  if (!env.JOURNAL_KV) {
    throw new Error("JOURNAL_KV 尚未綁定");
  }
  await env.JOURNAL_KV.put(ENTRIES_KEY, JSON.stringify(entries));
}

export default {
  async fetch(request, env) {
    const url = new URL(request.url);
    const origin = request.headers.get("Origin") || "";
    const headers = corsHeaders(origin, env);

    if (request.method === "OPTIONS") {
      return new Response(null, { status: 204, headers });
    }

    const path = url.pathname.replace(/\/+$/, "");

    if (path === `${API_PREFIX}/auth` && request.method === "POST") {
      try {
        const body = await request.json();
        const pwd = String(body?.password || "").trim();
        if (pwd && pwd === getExpectedPassword(env)) {
          return json({ ok: true }, 200, headers);
        }
        return json({ ok: false, error: "密碼錯誤" }, 401, headers);
      } catch {
        return json({ ok: false, error: "請求格式錯誤" }, 400, headers);
      }
    }

    if (path === API_PREFIX && request.method === "GET") {
      try {
        const entries = await readEntries(env);
        entries.sort((a, b) => (b.date || "").localeCompare(a.date || "") || (b.updatedAt || "").localeCompare(a.updatedAt || ""));
        return json({ ok: true, entries }, 200, headers);
      } catch (err) {
        return json({ ok: false, error: err.message || "讀取失敗" }, 500, headers);
      }
    }

    if (!isAuthorized(request, env)) {
      return json({ ok: false, error: "未授權：請先輸入正確密碼" }, 401, headers);
    }

    if (path === API_PREFIX && request.method === "POST") {
      try {
        const body = await request.json();
        const title = String(body?.title || "").trim();
        const content = String(body?.content || "").trim();
        const category = String(body?.category || "diary").trim();
        const period = String(body?.period || "").trim();
        const date = String(body?.date || new Date().toISOString().slice(0, 10)).trim();

        if (!title || !content) {
          return json({ ok: false, error: "標題與內容不能為空" }, 400, headers);
        }

        const now = new Date().toISOString();
        const entry = {
          id: crypto.randomUUID(),
          category,
          period,
          date,
          title,
          content,
          createdAt: now,
          updatedAt: now,
        };

        const entries = await readEntries(env);
        entries.unshift(entry);
        await writeEntries(env, entries);
        return json({ ok: true, entry }, 201, headers);
      } catch (err) {
        return json({ ok: false, error: err.message || "儲存失敗" }, 500, headers);
      }
    }

    if (path.startsWith(`${API_PREFIX}/`)) {
      const id = decodeURIComponent(path.slice(API_PREFIX.length + 1));
      const entries = await readEntries(env);
      const idx = entries.findIndex((item) => item.id === id);
      if (idx === -1) {
        return json({ ok: false, error: "找不到該筆紀錄" }, 404, headers);
      }

      if (request.method === "PUT") {
        try {
          const body = await request.json();
          const prev = entries[idx];
          entries[idx] = {
            ...prev,
            category: body?.category !== undefined ? String(body.category).trim() : prev.category,
            period: body?.period !== undefined ? String(body.period).trim() : prev.period,
            date: body?.date !== undefined ? String(body.date).trim() : prev.date,
            title: body?.title !== undefined ? String(body.title).trim() : prev.title,
            content: body?.content !== undefined ? String(body.content).trim() : prev.content,
            updatedAt: new Date().toISOString(),
          };
          await writeEntries(env, entries);
          return json({ ok: true, entry: entries[idx] }, 200, headers);
        } catch (err) {
          return json({ ok: false, error: err.message || "更新失敗" }, 500, headers);
        }
      }

      if (request.method === "DELETE") {
        try {
          entries.splice(idx, 1);
          await writeEntries(env, entries);
          return json({ ok: true }, 200, headers);
        } catch (err) {
          return json({ ok: false, error: err.message || "刪除失敗" }, 500, headers);
        }
      }
    }

    return json({ ok: false, error: "Not Found" }, 404, headers);
  },
};
