// Scenario D (ЛР7): читання замовлень — Shard-Local проти Cross-Shard (Fan-out).
//
// QUERY (змінна оточення) визначає тип запиту:
//   local   GET /orders?customer_id=..   історія клієнта: ключ шардингу є в запиті -> 1 шард
//   byid    GET /orders/{id}             шард обчислюється з id -> 1 шард
//   fanout  GET /orders?restaurant_id=.. фільтр не за ключем шардингу -> scatter-gather на всі шарди
//   stats   GET /orders/stats            аналітика: агрегація з усіх шардів
// setup створює CUSTOMERS клієнтів і по ORDERS_PER_CUSTOMER замовлень кожному (через API, тобто вже шардовано).
import { check } from 'k6';
import {
  buildOptions, buildSummary, createCustomers, get, loadCatalog, markStage, pick, rng, send, think,
} from './lib.js';

const QUERY = __ENV.QUERY || 'local';
const CUSTOMERS = Number(__ENV.CUSTOMERS || 100);
const ORDERS_PER_CUSTOMER = Number(__ENV.ORDERS_PER_CUSTOMER || 5);
const TRACKED = { counters: [], trends: [] };

export const options = buildOptions(TRACKED);

export function setup() {
  const restaurants = loadCatalog(true);
  const customers = createCustomers(CUSTOMERS);
  const orders = [];
  customers.forEach(function (c, i) {
    for (let k = 0; k < ORDERS_PER_CUSTOMER; k++) {
      const r = restaurants[(i + k) % restaurants.length];
      const res = send('POST', '/orders', {
        customer_id: c, restaurant_id: r.id, delivery_address: 'k6 scenario D',
        delivery_lat: r.lat, delivery_lng: r.lng, items: [{ menu_item_id: r.menu[0], quantity: 1 }],
      }, 'setup');
      if (res.status !== 201) throw new Error('POST /orders -> ' + res.status + ' ' + res.body);
      orders.push(res.json().id);
    }
  });
  return { restaurants: restaurants.map(function (r) { return r.id; }), customers: customers, orders: orders };
}

export function scenario(data) {
  markStage();
  let res;
  if (QUERY === 'byid') {
    res = get('/orders/' + pick(data.orders), 'GET /orders/{id}');
  } else if (QUERY === 'fanout') {
    res = get('/orders?restaurant_id=' + pick(data.restaurants) + '&limit=20', 'GET /orders?restaurant_id');
  } else if (QUERY === 'stats') {
    res = get('/orders/stats', 'GET /orders/stats');
  } else {
    res = get('/orders?customer_id=' + pick(data.customers) + '&limit=20', 'GET /orders?customer_id');
  }
  check(res, { 'status 200': function (r) { return r.status === 200; } });
  think();
}

export function handleSummary(data) {
  return buildSummary('scenario_d_orders', data, TRACKED);
}
