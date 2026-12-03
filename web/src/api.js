// Thin wrapper over fetch for the platform's public API.
const TOKEN_KEY = "appbuilder.token";
const USER_KEY = "appbuilder.user";

export function session() {
  try {
    const token = localStorage.getItem(TOKEN_KEY);
    const user = JSON.parse(localStorage.getItem(USER_KEY) || "null");
    return token && user ? { token, user } : null;
  } catch {
    return null;
  }
}

export function saveSession(token, user) {
  localStorage.setItem(TOKEN_KEY, token);
  localStorage.setItem(USER_KEY, JSON.stringify(user));
}

export function clearSession() {
  localStorage.removeItem(TOKEN_KEY);
  localStorage.removeItem(USER_KEY);
}

export class ApiError extends Error {
  constructor(status, detail) {
    super(typeof detail === "string" ? detail : describe(detail));
    this.status = status;
    this.detail = detail;
  }
}

function describe(detail) {
  if (!detail) return "request failed";
  if (detail.errors) return detail.errors.join("; ");
  if (detail.field_errors) return Object.values(detail.field_errors).join("; ");
  if (Array.isArray(detail)) return detail.map((d) => d.msg || JSON.stringify(d)).join("; ");
  return JSON.stringify(detail);
}

export async function api(method, path, body) {
  const headers = { "Content-Type": "application/json" };
  const s = session();
  if (s) headers.Authorization = `Bearer ${s.token}`;
  const resp = await fetch(`/api${path}`, {
    method,
    headers,
    body: body === undefined ? undefined : JSON.stringify(body),
  });
  if (resp.status === 401 && s) {
    clearSession();
    window.location.hash = "#/login";
  }
  if (resp.status === 204) return null;
  let data = null;
  try {
    data = await resp.json();
  } catch {
    /* empty or non-JSON body */
  }
  if (!resp.ok) throw new ApiError(resp.status, data?.detail ?? resp.statusText);
  return data;
}

// Record endpoints for a generated app.
export const records = {
  list: (appId, table, params = {}) =>
    api("GET", `/data/apps/${appId}/tables/${table}/records?${new URLSearchParams(params)}`),
  get: (appId, table, id) => api("GET", `/data/apps/${appId}/tables/${table}/records/${id}`),
  create: (appId, table, data) => api("POST", `/data/apps/${appId}/tables/${table}/records`, data),
  update: (appId, table, id, data) => api("PUT", `/data/apps/${appId}/tables/${table}/records/${id}`, data),
  remove: (appId, table, id) => api("DELETE", `/data/apps/${appId}/tables/${table}/records/${id}`),
};
