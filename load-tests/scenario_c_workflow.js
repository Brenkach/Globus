// Scenario C: Complex Workflow: наскрізний бізнес-сценарій від пошуку до доставки.
// Кроки: геопошук -> меню -> створення замовлення -> ACCEPTED -> призначення кур'єра ->
//        COOKING -> READY -> PICKED_UP -> DELIVERED -> перевірка фінального стану.
// Ресурсний профіль: змішане читання (кеш) і запис, блокування FOR UPDATE / SKIP LOCKED,
// геозапит із KNN-сортуванням. Одна ітерація = один повний бізнес-цикл (~10 запитів).
import { check } from 'k6';
import {
  allow409, buildOptions, buildSummary, cacheBypass, cacheHit, cacheMiss, createCouriers, createCustomers,
  flowsDone, get, loadCatalog, markStage, noCourier, pick, recordCache, rng, send, think, workflowMs,
} from './lib.js';

const CUSTOMERS = Number(__ENV.CUSTOMERS || 100);
const COURIERS = Number(__ENV.COURIERS || 300);
const TRACKED = {
  counters: ['cache_hit', 'cache_miss', 'cache_bypass', 'no_courier', 'workflows_completed'],
  trends: ['workflow_ms'],
};

export const options = buildOptions(TRACKED);

export function setup() {
  const restaurants = loadCatalog(true);
  return {
    restaurants: restaurants,
    customers: createCustomers(CUSTOMERS),
    couriers: createCouriers(COURIERS, restaurants, true),
  };
}

function ok(res, code, label) {
  const passed = check(res, { [label]: function (r) { return r.status === code; } });
  return passed;
}

export function scenario(data) {
  markStage();
  const t0 = Date.now();
  const r = pick(data.restaurants);

  // 1. Пошук ресторанів поруч
  let res = get('/restaurants?lat=' + r.lat.toFixed(3) + '&lng=' + r.lng.toFixed(3) + '&radius_m=3000',
    'GET /restaurants?lat&lng');
  recordCache(res);
  if (!ok(res, 200, 'search 200')) return;

  // 2. Меню обраного ресторану
  res = get('/restaurants/' + r.id + '/menu', 'GET /restaurants/{id}/menu');
  recordCache(res);
  if (!ok(res, 200, 'menu 200')) return;
  const menu = res.json().map(function (i) { return i.id; });
  if (menu.length === 0) return;

  // 3. Створення замовлення (1-2 страви)
  const items = [{ menu_item_id: pick(menu), quantity: 1 + Math.floor(rng() * 2) }];
  res = send('POST', '/orders', {
    customer_id: pick(data.customers), restaurant_id: r.id, delivery_address: 'k6 workflow st. 1',
    delivery_lat: r.lat + (rng() - 0.5) * 0.02, delivery_lng: r.lng + (rng() - 0.5) * 0.02, items: items,
  }, 'POST /orders');
  if (!ok(res, 201, 'order created 201')) return;
  const id = res.json().id;

  // 4. Ресторан приймає замовлення
  res = send('PATCH', '/orders/' + id + '/status', { status: 'ACCEPTED' }, 'PATCH /orders/{id}/status');
  if (!ok(res, 200, 'accepted 200')) return;

  // 5. Призначення найближчого кур'єра. 409 = немає вільних кур'єрів (бізнес-відповідь, не збій).
  res = send('POST', '/orders/' + id + '/assign-courier', null, 'POST /orders/{id}/assign-courier',
    { responseCallback: allow409 });
  if (res.status === 409) {
    noCourier.add(1);
    send('PATCH', '/orders/' + id + '/status', { status: 'CANCELLED' }, 'PATCH /orders/{id}/status');
    return;
  }
  if (!ok(res, 200, 'courier assigned 200')) return;

  // 6. Приготування, видача, доставка (кур'єр звільняється при DELIVERED)
  const steps = ['COOKING', 'READY', 'PICKED_UP', 'DELIVERED'];
  for (let i = 0; i < steps.length; i++) {
    res = send('PATCH', '/orders/' + id + '/status', { status: steps[i] }, 'PATCH /orders/{id}/status');
    if (!ok(res, 200, 'status ' + steps[i] + ' 200')) return;
  }

  // 7. Клієнт перевіряє підсумковий стан
  res = get('/orders/' + id, 'GET /orders/{id}');
  if (!check(res, { 'final state DELIVERED': function (x) { return x.status === 200 && x.json().status === 'DELIVERED'; } })) return;

  workflowMs.add(Date.now() - t0);
  flowsDone.add(1);
  think();
}

export function handleSummary(data) {
  return buildSummary('scenario_c_workflow', data, TRACKED);
}
