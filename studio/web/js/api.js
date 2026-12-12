/** Studio HTTP API 薄封装：统一 JSON、错误与 POST 请求。 */

export async function api(path, options = {}) {
  const init = { ...options };
  if (init.body !== undefined) {
    init.headers = {
      "Content-Type": "application/json",
      ...(init.headers || {}),
    };
  }
  const response = await fetch(path, init);
  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    throw new Error(payload.error || `请求失败（${response.status}）`);
  }
  return payload;
}

export function post(path, body = {}) {
  return api(path, {
    method: "POST",
    body: JSON.stringify(body),
  });
}

export function getState() {
  return api("/api/state");
}
