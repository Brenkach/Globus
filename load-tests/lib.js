// Спільна бібліотека для сценаріїв навантаження ЛР5 (k6).
//
// Профіль навантаження: кожен рівень (10, 25, 50, 100, 200 VUs) це окремий сценарій k6 з власним тегом
// stage=vuN, тому k6 рахує метрики окремо для кожного рівня. Перед ними йде Warm-up (stage=warmup),
// його результати в таблицю не потрапляють.
//
// Режими (змінна MODE):
//   closed (за замовчуванням): N VUs безперервно шлють запити (constant-vus). Класична модель із ЛР.
//   open: фіксована інтенсивність N запитів/с (constant-arrival-rate). Не «пригальмовує» разом із системою,
//         тому показує dropped_iterations і дозволяє порівняти з closed-моделлю (Coordinated Omission).
import http from 'k6/http';
import exec from 'k6/execution';
import { sleep } from 'k6';
import { Counter, Trend } from 'k6/metrics';

export const BASE = __ENV.BASE_URL || 'http://lb:8080';
export const MODE = __ENV.MODE === 'open' ? 'open' : 'closed';
export const LEVELS = String(__ENV.LEVELS || '10,25,50,100,200')
  .split(',').map(function (s) { return Number(s.trim()); }).filter(function (n) { return n > 0; });
export const STAGE_S = Number(__ENV.STAGE_S || 40);
export const WARMUP_S = Number(__ENV.WARMUP_S || 30);
export const WARMUP_LEVEL = Number(__ENV.WARMUP_LEVEL || (MODE === 'open' ? 50 : 10));
export const GAP_S = Number(__ENV.GAP_S || 5);
export const MAX_VUS = Number(__ENV.MAX_VUS || 1000);
export const THINK_MS = Number(__ENV.THINK_MS || 0);
export const RUN_LABEL = __ENV.RUN_LABEL || 'run';
export const RESULTS_DIR = __ENV.RESULTS_DIR || '/results';

// ---------------------------------------------------------------- детермінований генератор випадкових чисел
// Кожен VU має власну послідовність, яка залежить лише від SEED і номера VU: прогони відтворювані.
function mulberry32(a) {
  return function () {
    a |= 0; a = (a + 0x6D2B79F5) | 0;
    let t = Math.imul(a ^ (a >>> 15), 1 | a);
    t = (t + Math.imul(t ^ (t >>> 7), 61 | t)) ^ t;
    return ((t ^ (t >>> 14)) >>> 0) / 4294967296;
  };
}
const SEED = Number(__ENV.SEED || 42);
export const rng = mulberry32(SEED * 100003 + (typeof __VU === 'number' ? __VU : 0) * 7919 + 1);
export function pick(arr) { return arr[Math.floor(rng() * arr.length)]; }
export function think() { if (THINK_MS > 0) sleep(THINK_MS / 1000); }

// ---------------------------------------------------------------- власні метрики
export const cacheHit = new Counter('cache_hit');
export const cacheMiss = new Counter('cache_miss');
export const cacheBypass = new Counter('cache_bypass');
export const noCourier = new Counter('no_courier');
export const flowsDone = new Counter('workflows_completed');
export const workflowMs = new Trend('workflow_ms', true);

export function recordCache(res) {
  const c = res.headers['X-Cache'];
  if (c === 'HIT') cacheHit.add(1);
  else if (c === 'MISS') cacheMiss.add(1);
  else if (c === 'BYPASS') cacheBypass.add(1);
}

// ---------------------------------------------------------------- профіль навантаження
export function stageName(n) { return (MODE === 'open' ? 'rps' : 'vu') + n; }

function stageScenario(name, level, durationS, startS) {
  const common = {
    exec: 'scenario',
    startTime: startS + 's',
    duration: durationS + 's',
    gracefulStop: '10s',
    tags: { stage: name },
  };
  if (MODE === 'open') {
    return Object.assign({
      executor: 'constant-arrival-rate',
      rate: level,
      timeUnit: '1s',
      preAllocatedVUs: Math.min(MAX_VUS, Math.max(20, Math.ceil(level / 2))),
      maxVUs: MAX_VUS,
    }, common);
  }
  return Object.assign({ executor: 'constant-vus', vus: level }, common);
}

// tracked: { counters: [...], trends: [...] }: власні метрики, які треба розкласти по рівнях.
export function buildOptions(tracked) {
  tracked = tracked || { counters: [], trends: [] };
  const scenarios = {};
  const thresholds = {};
  let start = 0;
  if (WARMUP_S > 0) {
    scenarios.warmup = stageScenario('warmup', WARMUP_LEVEL, WARMUP_S, start);
    start += WARMUP_S + GAP_S;
  }
  LEVELS.forEach(function (n) {
    const name = stageName(n);
    scenarios[name] = stageScenario(name, n, STAGE_S, start);
    start += STAGE_S + GAP_S;
    // Порожні «пороги» потрібні лише для того, щоб k6 виводив підметрики {stage:...} у підсумок.
    thresholds['http_req_duration{stage:' + name + '}'] = ['max>=0'];
    thresholds['http_reqs{stage:' + name + '}'] = ['count>=0'];
    thresholds['http_req_failed{stage:' + name + '}'] = ['rate>=0'];
    tracked.counters.forEach(function (c) { thresholds[c + '{stage:' + name + '}'] = ['count>=0']; });
    tracked.trends.forEach(function (t) { thresholds[t + '{stage:' + name + '}'] = ['max>=0']; });
    if (MODE === 'open') thresholds['dropped_iterations{stage:' + name + '}'] = ['count>=0'];
  });
  return {
    scenarios: scenarios,
    thresholds: thresholds,
    setupTimeout: '300s',
    summaryTrendStats: ['avg', 'min', 'med', 'max', 'p(90)', 'p(95)', 'p(99)'],
  };
}

// Перша ітерація кожного сценарію друкує мітку часу. Оркестратор по ній знаходить точні межі
// кожного рівня й відносить до них вимірювання CPU контейнерів.
export function markStage() {
  if (exec.scenario.iterationInTest === 0) {
    console.log('K6_STAGE ' + RUN_LABEL + ' ' + exec.scenario.name + ' ' + Date.now());
  }
}

// ---------------------------------------------------------------- HTTP-хелпери
const JSON_HEADERS = { 'Content-Type': 'application/json' };

export function get(path, name, extra) {
  return http.get(BASE + path, Object.assign({ tags: { name: name } }, extra || {}));
}

export function send(method, path, body, name, extra) {
  const payload = body === null || body === undefined ? null : JSON.stringify(body);
  return http.request(method, BASE + path, payload,
    Object.assign({ headers: JSON_HEADERS, tags: { name: name } }, extra || {}));
}

// 409 від assign-courier ("немає вільних кур'єрів") це бізнес-відповідь, а не збій сервісу.
export const allow409 = http.expectedStatuses({ min: 200, max: 399 }, 409);

// ---------------------------------------------------------------- підготовка даних (setup)
function phone(prefix, i) {
  const s = String((Date.now() % 100000000 + i) % 100000000);
  return prefix + '00000000'.slice(s.length) + s;
}

function createUnique(path, makeBody, name) {
  for (let attempt = 0; attempt < 20; attempt++) {
    const res = send('POST', path, makeBody(attempt), name);
    if (res.status === 201) return res.json();
    if (res.status !== 409) throw new Error('POST ' + path + ' -> ' + res.status + ' ' + res.body);
  }
  throw new Error('Не вдалося створити унікальний ресурс: ' + path);
}

export function loadCatalog(withMenus) {
  const res = http.get(BASE + '/restaurants?limit=100', { tags: { name: 'setup' } });
  if (res.status !== 200) throw new Error('GET /restaurants -> ' + res.status + '. Система не готова?');
  const restaurants = res.json().filter(function (r) { return r.is_active; });
  if (restaurants.length === 0) {
    throw new Error('У БД немає ресторанів. Запустіть: docker compose exec app1 python -m app.seed');
  }
  if (withMenus) {
    restaurants.forEach(function (r) {
      const m = http.get(BASE + '/restaurants/' + r.id + '/menu', { tags: { name: 'setup' } });
      r.menu = m.json().filter(function (i) { return i.is_available; }).map(function (i) { return i.id; });
    });
    const withItems = restaurants.filter(function (r) { return r.menu.length > 0; });
    if (withItems.length === 0) throw new Error('Жоден ресторан не має доступних страв');
    return withItems;
  }
  return restaurants;
}

// Тестові клієнти й кур'єри мають ім'я з префіксом k6-: оркестратор видаляє їх після прогону.
export function createCustomers(n) {
  const ids = [];
  for (let i = 0; i < n; i++) {
    const c = createUnique('/customers', function (a) {
      return { name: 'k6-customer-' + i, phone: phone('+38050', i + a * 1000003) };
    }, 'setup');
    ids.push(c.id);
  }
  return ids;
}

export function createCouriers(n, restaurants, makeAvailable) {
  const setupRng = mulberry32(SEED);
  const ids = [];
  for (let i = 0; i < n; i++) {
    const c = createUnique('/couriers', function (a) {
      return { name: 'k6-courier-' + i, phone: phone('+38067', i + a * 1000003) };
    }, 'setup');
    if (makeAvailable) {
      const r = restaurants[i % restaurants.length];
      send('PATCH', '/couriers/' + c.id + '/status', { status: 'AVAILABLE' }, 'setup');
      send('PUT', '/couriers/' + c.id + '/location',
        { lat: r.lat + (setupRng() - 0.5) * 0.02, lng: r.lng + (setupRng() - 0.5) * 0.02 }, 'setup');
    }
    ids.push(c.id);
  }
  return ids;
}

// ---------------------------------------------------------------- підсумок
function vals(data, key) {
  const m = data.metrics[key];
  return m && m.values ? m.values : {};
}
function r2(x) { return Math.round((x || 0) * 100) / 100; }

export function buildSummary(scenario, data, tracked) {
  tracked = tracked || { counters: [], trends: [] };
  const stages = LEVELS.map(function (n) {
    const name = stageName(n);
    const dur = vals(data, 'http_req_duration{stage:' + name + '}');
    const count = vals(data, 'http_reqs{stage:' + name + '}').count || 0;
    const fail = vals(data, 'http_req_failed{stage:' + name + '}');
    const extra = {};
    tracked.counters.forEach(function (c) { extra[c] = vals(data, c + '{stage:' + name + '}').count || 0; });
    tracked.trends.forEach(function (t) {
      const v = vals(data, t + '{stage:' + name + '}');
      extra[t + '_p50'] = r2(v.med); extra[t + '_p95'] = r2(v['p(95)']); extra[t + '_p99'] = r2(v['p(99)']);
    });
    if (MODE === 'open') extra.dropped_iterations = vals(data, 'dropped_iterations{stage:' + name + '}').count || 0;
    return {
      stage: name, level: n, requests: count, rps: r2(count / STAGE_S),
      avg: r2(dur.avg), p50: r2(dur.med), p90: r2(dur['p(90)']), p95: r2(dur['p(95)']), p99: r2(dur['p(99)']),
      max: r2(dur.max), error_rate: Math.round((fail.rate || 0) * 100000) / 100000, extra: extra,
    };
  });
  const result = {
    scenario: scenario, label: RUN_LABEL, mode: MODE, unit: MODE === 'open' ? 'RPS' : 'VUs',
    stage_s: STAGE_S, warmup_s: WARMUP_S, gap_s: GAP_S, seed: SEED, think_ms: THINK_MS, stages: stages,
  };
  const pad = function (v, w) { v = String(v); while (v.length < w) v = ' ' + v; return v; };
  const lines = [
    '', '=== ' + scenario + ' [' + RUN_LABEL + '] mode=' + MODE + ' ===',
    pad(result.unit, 8) + pad('reqs', 9) + pad('RPS', 9) + pad('avg', 9) + pad('p50', 9) + pad('p95', 9) + pad('p99', 9) + pad('err%', 8),
  ];
  stages.forEach(function (s) {
    lines.push(pad(s.level, 8) + pad(s.requests, 9) + pad(s.rps, 9) + pad(s.avg, 9) + pad(s.p50, 9) +
      pad(s.p95, 9) + pad(s.p99, 9) + pad(r2(s.error_rate * 100), 8));
  });
  lines.push('(latency in ms; warm-up excluded)', '');
  const out = {};
  out[RESULTS_DIR + '/' + scenario + '__' + RUN_LABEL + '.json'] = JSON.stringify(result, null, 2);
  out.stdout = lines.join('\n');
  return out;
}
