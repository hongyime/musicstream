import http from 'k6/http';
import { check, sleep } from 'k6';

export const options = {
  stages: [
    { duration: '1m', target: 5 },
    { duration: '2m', target: 10 },
    { duration: '1m', target: 0 },
  ],
  thresholds: {
    http_req_duration: ['p(95)<3000'],
    http_req_failed: ['rate<0.01'],
  },
};

const BASE = __ENV.DAEMON_URL || 'http://localhost:9079';
const TOKEN = __ENV.DAEMON_API_TOKEN || '';

export default function () {
  const params = TOKEN ? { headers: { Authorization: `Bearer ${TOKEN}` } } : {};
  check(http.get(`${BASE}/health`, params), { 'health ok': (r) => r.status < 500 });
  check(http.get(`${BASE}/api/musicstream/stats`, params), { 'stats ok': (r) => r.status < 500 });
  sleep(1);
}
