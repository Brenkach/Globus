// Scenario B: Write-Intensive: створення замовлень та потік геопозицій кур'єрів.
// Ресурсний профіль: I/O PostgreSQL (WAL, fsync при COMMIT), транзакційні блокування,
// оновлення GiST-індексу кур'єрів, CPU валідації та серіалізації.
//
// Мікс: ORDER_SHARE (за замовчуванням 0.7) POST /orders, решта PUT /couriers/{id}/location.
import { check } from 'k6';
import {
  buildOptions, buildSummary, createCouriers, createCustomers, loadCatalog, markStage, pick, rng, send, think,
} from './lib.js';

const ORDER_SHARE = Number(__ENV.ORDER_SHARE || 0.7);
const CUSTOMERS = Number(__ENV.CUSTOMERS || 100);
const COURIERS = Number(__ENV.COURIERS || 50);
const TRACKED = { counters: [], trends: [] };

export const options = buildOptions(TRACKED);

export function setup() {
  const restaurants = loadCatalog(true);
  return {
    restaurants: restaurants,
    customers: createCustomers(CUSTOMERS),
    couriers: createCouriers(COURIERS, restaurants, false),
  };
}

function randomItems(menu) {
  const n = 1 + Math.floor(rng() * Math.min(3, menu.length));
  const pool = menu.slice();
  const items = [];
  for (let i = 0; i < n; i++) {
    const idx = Math.floor(rng() * pool.length);
    items.push({ menu_item_id: pool.splice(idx, 1)[0], quantity: 1 + Math.floor(rng() * 3) });
  }
  return items;
}

export function scenario(data) {
  markStage();
  if (rng() < ORDER_SHARE) {
    const r = pick(data.restaurants);
    const res = send('POST', '/orders', {
      customer_id: pick(data.customers),
      restaurant_id: r.id,
      delivery_address: 'k6 load test st. 1',
      delivery_lat: r.lat + (rng() - 0.5) * 0.02,
      delivery_lng: r.lng + (rng() - 0.5) * 0.02,
      items: randomItems(r.menu),
    }, 'POST /orders');
    check(res, { 'order created (201)': function (x) { return x.status === 201; } });
  } else {
    const r = pick(data.restaurants);
    const res = send('PUT', '/couriers/' + pick(data.couriers) + '/location',
      { lat: r.lat + (rng() - 0.5) * 0.04, lng: r.lng + (rng() - 0.5) * 0.04 }, 'PUT /couriers/{id}/location');
    check(res, { 'location updated (200)': function (x) { return x.status === 200; } });
  }
  think();
}

export function handleSummary(data) {
  return buildSummary('scenario_b_write', data, TRACKED);
}
