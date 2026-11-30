import http from 'k6/http';
import { check, sleep } from 'k6';

export const options = {
  vus: 1,
  duration: '30s',
  thresholds: {
    http_req_duration: ['p(95)<3000'],
    http_req_failed: ['rate<0.01'],
  },
};

const BASE = __ENV.DAEMON_URL || 'http://localhost:9079';
const TOKEN = __ENV.DAEMON_API_TOKEN || '';

export default function () {
  const params = TOKEN ? { headers: { Authorization: `Bearer ${TOKEN}` } } : {};
  const checks = {
    '/health': http.get(`${BASE}/health`, params),
    '/openapi.json': http.get(`${BASE}/openapi.json`, params),
    '/api/musicstream/stats': http.get(`${BASE}/api/musicstream/stats`, params),
  };
  for (const [path, res] of Object.entries(checks)) {
    check(res, { [`${path} <3s`]: (r) => r.status < 500 && r.timings.duration < 3000 });
  }
  sleep(1);
}
