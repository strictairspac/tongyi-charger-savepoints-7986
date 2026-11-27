import { request, requestWithHeaders } from "./http.js";

export const api = {
  config: () => request("/workbench"),
  login: data => request("/auth/login", {method: "POST", data}),
  cases: () => request("/cases"),
  createCase: data => request("/cases", {method: "POST", data}),
  runs: () => request("/runs"),
  run: (id, signal) => request(`/runs/${id}`, {signal}),
  enqueue: (id, data) => request(`/cases/${id}/runs`, {method: "POST", data}),
  review: id => request(`/runs/${id}/review`),
  submitReview: (id, data) => request(`/runs/${id}/review`, {method: "POST", data}),
  export: id => request(`/runs/${id}/export`, {raw: true}),
  // 首次不带游标，返回 {body, headers}，headers 里可能有 X-Next-Cursor。
  auditFirst: (limit = 25) => requestWithHeaders(`/audit?limit=${limit}`, {signal: AbortSignal.timeout(5000)}),
  auditPage: (cursor, limit = 25) =>
    requestWithHeaders(`/audit?limit=${limit}&cursor=${encodeURIComponent(cursor)}`, {signal: AbortSignal.timeout(5000)}),
  auditMigration: () => request("/audit/migration", {signal: AbortSignal.timeout(5000)}),
};
