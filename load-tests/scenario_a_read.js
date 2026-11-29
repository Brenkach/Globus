// Scenario A: Read-Intensive (каталог): геопошук ресторанів, меню, картка ресторану.
// Ресурсний профіль: Redis (cache layer), CPU серіалізації JSON, читання PostGIS при промахах кешу.
//
// Мікс запитів: 50% геопошук, 30% меню, 20% картка ресторану.
// KEYS: кількість різних точок геопошуку (розмір ключового простору кешу, за замовчуванням 200).
import { check } from 'k6';
import {
  buildOptions, buildSummary, get, loadCatalog, markStage, pick, recordCache, rng, think,
} from './lib.js';

const KEYS = Number(__ENV.KEYS || 200);
const RADIUS_M = 3000;
const TRACKED = { counters: ['cache_hit', 'cache_miss', 'cache_bypass'], trends: [] };

export const options = buildOptions(TRACKED);

function round3(x) { return Math.round(x * 1000) / 1000; }

export function setup() {
  const restaurants = loadCatalog(false);
  // Сітка точок із кроком 0.001° (~110 м): рівно KEYS різних ключів кешу (сервер округлює до 3 знаків).
  const R = restaurants.length;
  const perRestaurant = Math.ceil(KEYS / R);
  const side = Math.ceil(Math.sqrt(perRestaurant));
  const points = [];
  for (let k = 0; k < KEYS; k++) {
    const r = restaurants[k % R];
    const m = Math.floor(k / R);
    points.push({
      lat: round3(r.lat + ((m % side) - Math.floor(side / 2)) * 0.001),
      lng: round3(r.lng + (Math.floor(m / side) - Math.floor(side / 2)) * 0.001),
    });
  }
  return { restaurants: restaurants.map(function (r) { return r.id; }), points: points };
}

export function scenario(data) {
  markStage();
  const x = rng();
  let res;
  if (x < 0.5) {
    const p = pick(data.points);
    res = get('/restaurants?lat=' + p.lat.toFixed(3) + '&lng=' + p.lng.toFixed(3) + '&radius_m=' + RADIUS_M,
      'GET /restaurants?lat&lng');
  } else if (x < 0.8) {
    res = get('/restaurants/' + pick(data.restaurants) + '/menu', 'GET /restaurants/{id}/menu');
  } else {
    res = get('/restaurants/' + pick(data.restaurants), 'GET /restaurants/{id}');
  }
  check(res, { 'status 200': function (r) { return r.status === 200; } });
  recordCache(res);
  think();
}

export function handleSummary(data) {
  return buildSummary('scenario_a_read', data, TRACKED);
}
