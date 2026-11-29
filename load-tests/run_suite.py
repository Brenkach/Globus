#!/usr/bin/env python3
"""Оркестратор навантажувальних експериментів ЛР5 (лише стандартна бібліотека Python 3.9+).

Що робить: керує середовищем (кількість екземплярів, кеш), запускає k6 у контейнері, паралельно знімає
завантаження CPU контейнерів, підключення до БД і лічильники транзакцій, після прогону прибирає тестові дані.
Результати: load-tests/results/*.json  ->  потім  python load-tests/report.py

Команди:
    python load-tests/run_suite.py check             перевірка готовності (docker, k6, сид-дані, пул)
    python load-tests/run_suite.py baseline          три сценарії A/B/C: розігрів + ступені 10-25-50-100-200 VUs
    python load-tests/run_suite.py scale             1 / 2 / 3 екземпляри в тотожних умовах
    python load-tests/run_suite.py cache             кеш: Disabled / Cold / Warm
    python load-tests/run_suite.py open              відкрита модель (фіксований RPS), демонстрація Coordinated Omission
    python load-tests/run_suite.py all               усе вищеперелічене + звіт
    python load-tests/run_suite.py replication       ЛР6: Single Primary vs Primary + Replica (Scenario A, без кешу)
    python load-tests/run_suite.py sharding          ЛР7: 1 шард vs 2 шарди: запис (B), shard-local і fan-out читання (D)
    python load-tests/run_suite.py report            лише побудова звіту з наявних результатів

Корисні опції: --quick (короткий пробний прогін для перевірки конвеєра), --scenarios a,b,c,
               --levels 10,50,100, --stage-s 40, --warmup-s 30, --keep-data, --no-clean.
На Windows замість python можна використовувати py.
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
RESULTS = HERE / "results"
sys.path.insert(0, str(ROOT / "scripts"))

try:  # допоміжні функції з ЛР3 (керування пулом HAProxy)
    from _lb import (LB_URL, SERVERS, current_algorithm, flush_cache, pool_status, run, start, stop,
                     wait_pool)
except ImportError as exc:  # pragma: no cover
    sys.exit(f"Не вдалося імпортувати scripts/_lb.py ({exc}). Запускайте з кореня репозиторію Globus.")

SCRIPTS = {"a": "scenario_a_read.js", "b": "scenario_b_write.js", "c": "scenario_c_workflow.js",
           "d": "scenario_d_orders.js"}
NAMES = {"a": "scenario_a_read", "b": "scenario_b_write", "c": "scenario_c_workflow", "d": "scenario_d_orders"}
COMPOSE_K6 = ["docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.loadtest.yml"]

FULL = dict(levels="10,25,50,100,200", stage_s=40, warmup_s=30,
            scale_level="100", scale_stage_s=60, scale_warmup_s=20,
            cache_level="50", cache_stage_s=20, cache_warmup_s=20, cache_keys=1000,
            open_levels="100,200,400,800",
            repl_levels="10,25,50,100,200", repl_stage_s=30, repl_warmup_s=20,
            shard_levels="10,25,50,100,200", shard_stage_s=30, shard_warmup_s=15)
QUICK = dict(levels="5,10", stage_s=10, warmup_s=5,
             scale_level="10", scale_stage_s=10, scale_warmup_s=5,
             cache_level="10", cache_stage_s=10, cache_warmup_s=5, cache_keys=100,
             open_levels="20,40",
             repl_levels="5,10", repl_stage_s=10, repl_warmup_s=5,
             shard_levels="5,10", shard_stage_s=10, shard_warmup_s=5)


# ---------------------------------------------------------------- допоміжне: shell, psql, статистика

def sh(args: list[str], timeout: float | None = None, check: bool = False) -> str:
    res = subprocess.run(args, cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace",
                         timeout=timeout)
    if check and res.returncode != 0:
        raise RuntimeError(f"{' '.join(args)}\n{res.stderr.strip()}")
    return res.stdout


def psql(sql: str) -> str:
    return sh(["docker", "compose", "exec", "-T", "db", "psql", "-U", "globus", "-d", "globus", "-Atc", sql],
              timeout=60)


def http_json(path: str, timeout: float = 5):
    try:
        with urllib.request.urlopen(LB_URL + path, timeout=timeout) as r:
            return json.loads(r.read().decode())
    except (urllib.error.URLError, OSError, ValueError):
        return None


def docker_cpu() -> dict[str, float]:
    """CPU (%) кожного контейнера проєкту. 100% = одне ядро."""
    try:
        out = sh(["docker", "stats", "--no-stream", "--format", "{{json .}}"], timeout=30)
    except (subprocess.TimeoutExpired, FileNotFoundError):
        return {}
    cpu = {}
    for line in out.splitlines():
        try:
            row = json.loads(line)
        except ValueError:
            continue
        name = row.get("Name", "")
        if not name.startswith("globus-"):
            continue
        svc = name[len("globus-"):]
        svc = "k6" if svc.startswith("k6") else svc.rsplit("-", 1)[0]
        try:
            cpu[svc] = float(str(row.get("CPUPerc", "0")).rstrip("%"))
        except ValueError:
            pass
    return cpu


def db_counters() -> tuple[int | None, int | None]:
    """(кількість підключень до БД, сумарна кількість транзакцій commit+rollback)."""
    try:
        out = psql("SELECT (SELECT count(*) FROM pg_stat_activity WHERE datname='globus'),"
                   " (SELECT xact_commit+xact_rollback FROM pg_stat_database WHERE datname='globus')").strip()
        conns, tx = out.split("|")
        return int(conns), int(tx)
    except (ValueError, subprocess.TimeoutExpired):
        return None, None


class Sampler(threading.Thread):
    """Знімає CPU контейнерів і лічильники БД раз на кілька секунд протягом прогону."""

    def __init__(self, interval: float = 3.0) -> None:
        super().__init__(daemon=True)
        self.interval = interval
        self.samples: list[dict] = []
        self._stop_evt = threading.Event()

    def run(self) -> None:
        while not self._stop_evt.is_set():
            t0 = time.time()
            cpu = docker_cpu()
            conns, tx = db_counters()
            self.samples.append({"t": time.time(), "cpu": cpu, "db_conns": conns, "db_tx": tx})
            self._stop_evt.wait(max(0.0, self.interval - (time.time() - t0)))

    def stop(self) -> None:
        self._stop_evt.set()
        self.join(timeout=20)


def aggregate_stage(samples: list[dict], start_t: float, end_t: float) -> dict:
    """Метрики ресурсів у межах одного рівня навантаження (беремо останні 75% рівня: після виходу на режим)."""
    lo = start_t + 0.25 * (end_t - start_t)
    window = [s for s in samples if lo <= s["t"] <= end_t]
    all_in = [s for s in samples if start_t <= s["t"] <= end_t]
    out: dict = {"samples": len(window)}
    cpu_avg, cpu_max = {}, {}
    for svc in sorted({k for s in window for k in s["cpu"]}):
        vals = [s["cpu"][svc] for s in window if svc in s["cpu"]]
        cpu_avg[svc] = round(sum(vals) / len(vals), 1)
        cpu_max[svc] = round(max(vals), 1)
    out["cpu_avg"], out["cpu_max"] = cpu_avg, cpu_max
    totals = [sum(s["cpu"].values()) for s in window if s["cpu"]]
    out["total_cpu_avg"] = round(sum(totals) / len(totals), 1) if totals else None
    conns = [s["db_conns"] for s in all_in if s["db_conns"] is not None]
    out["db_conns_max"] = max(conns) if conns else None
    tx = [(s["t"], s["db_tx"]) for s in all_in if s["db_tx"] is not None]
    out["db_tx_per_s"] = (round((tx[-1][1] - tx[0][1]) / (tx[-1][0] - tx[0][0]), 1)
                          if len(tx) >= 2 and tx[-1][0] > tx[0][0] else None)
    return out


# ---------------------------------------------------------------- середовище

def read(path: Path) -> str:
    return path.read_text(encoding="utf-8") if path.exists() else ""


def collect_env() -> dict:
    """Baseline Environment Specification: ресурси, кількість екземплярів, пул з'єднань, стан кешу."""
    compose = read(ROOT / "docker-compose.yml")
    config = read(ROOT / "app" / "core" / "config.py")
    loadtest = read(ROOT / "docker-compose.loadtest.yml")

    def grab(pattern: str, text: str, default: str = "?") -> str:
        m = re.search(pattern, text)
        return m.group(1) if m else default

    ncpu = mem = None
    try:
        info = sh(["docker", "info", "--format", "{{.NCPU}} {{.MemTotal}}"], timeout=20).split()
        ncpu, mem = int(info[0]), int(info[1])
    except (ValueError, IndexError, subprocess.TimeoutExpired):
        pass
    try:
        status = pool_status()
    except Exception:  # noqa: BLE001
        status = {}
    pool = int(grab(r"db_pool_size:\s*int\s*=\s*(\d+)", config, "10"))
    overflow = int(grab(r"db_max_overflow:\s*int\s*=\s*(\d+)", config, "5"))
    haproxy_img = grab(r"image: (haproxy:[\w.\-]+)", compose)
    redis_img = grab(r"image: (redis:[\w.\-]+)", compose)
    redis_mem = grab(r"--maxmemory\W+(\w+)", compose)
    redis_pol = grab(r"maxmemory-policy\W+([\w-]+)", compose)
    db_img = grab(r"image: (postgis/postgis:[\w.\-]+)", compose)
    algorithm = current_algorithm()
    return {
        "date": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "os": platform.platform(),
        "host_cpus": ncpu,
        "host_mem_gib": round(mem / 2**30, 1) if mem else None,
        "app_cpus_per_instance": float(os.environ.get("APP_CPUS", grab(r"APP_CPUS:-([\d.]+)", compose, "0.5"))),
        "k6_cpus": float(os.environ.get("K6_CPUS", grab(r"K6_CPUS:-([\d.]+)", loadtest, "2"))),
        "k6_image": os.environ.get("K6_IMAGE", grab(r"K6_IMAGE:-([^}]+)\}", loadtest, "grafana/k6")),
        "instances_up": sorted(n for n, st in status.items() if st.startswith("UP")) or None,
        "lb": "HAProxy (" + haproxy_img + "), algorithm: " + algorithm,
        "db": db_img + " (CPU/RAM limits: none)",
        "db_pool_per_instance": str(pool) + " + " + str(overflow) + " overflow",
        "db_pool_capacity_per_instance": pool + overflow,
        "redis": redis_img + ", maxmemory " + redis_mem + ", policy " + redis_pol,
        "cache_default": "enabled (Cache-Aside, TTL: restaurant 600 s, menu 300 s, nearby 60 s)",
        "python": platform.python_version(),
    }


def check_env() -> bool:
    ok = True
    print("1) Docker...", end=" ")
    try:
        sh(["docker", "version", "--format", "{{.Server.Version}}"], timeout=20, check=True)
        print("ok")
    except Exception as exc:  # noqa: BLE001
        print(f"НЕМАЄ ({exc})")
        return False
    print("2) Балансувальник і пул...", end=" ")
    try:
        st = pool_status()
        print(", ".join(f"{k}:{v}" for k, v in sorted(st.items())))
    except Exception as exc:  # noqa: BLE001
        print(f"НЕДОСТУПНИЙ ({exc}). Запустіть: docker compose up -d --build")
        ok = False
    print("3) Сид-дані...", end=" ")
    data = http_json("/restaurants?limit=5")
    if data:
        print(f"ok ({len(data)}+ ресторанів)")
    else:
        print("ПОРОЖНЬО. Виконайте: docker compose exec app1 python -m app.seed")
        ok = False
    print("4) Образ k6...", end=" ")
    out = sh(COMPOSE_K6 + ["run", "--rm", "--no-deps", "-T", "k6", "version"], timeout=600)
    print(out.strip().splitlines()[0] if out.strip() else "ПОМИЛКА (перевірте доступ до Docker Hub)")
    ok = ok and bool(out.strip())
    return ok


# ---------------------------------------------------------------- керування конфігурацією

def set_instances(n: int) -> None:
    active, idle = SERVERS[:n], SERVERS[n:]
    for name in active:
        start(name)
    for name in idle:
        stop(name)
    wait_pool(set(active))
    time.sleep(3)


def set_cache(enabled: bool) -> None:
    """Перестворює екземпляри з CACHE_ENABLED=true/false (змінна підставляється в docker-compose.yml)."""
    run("docker compose up -d --no-deps " + " ".join(SERVERS), extra_env={"CACHE_ENABLED": "true" if enabled else "false"})
    wait_pool(set(SERVERS))
    time.sleep(3)


def set_topology(replica: bool, cache: bool, app_cpus: str | None = None) -> None:
    """ЛР6: перестворює екземпляри з READ_REPLICA_ENABLED і CACHE_ENABLED (підставляються в docker-compose.yml).

    Single Primary: репліку зупинено, усі читання йдуть на Primary.
    Primary + Replica: репліка працює, eventual-читання йдуть на неї.
    """
    if replica:
        sh(["docker", "compose", "up", "-d", "db-replica"], timeout=300, check=True)
        deadline = time.time() + 120
        while time.time() < deadline and "t" not in sh(
                ["docker", "compose", "exec", "-T", "db-replica", "psql", "-U", "globus", "-d", "globus", "-Atc",
                 "SELECT pg_is_in_recovery()"], timeout=30):
            time.sleep(2)
    else:
        sh(["docker", "compose", "stop", "db-replica"], timeout=120)
    env = {"READ_REPLICA_ENABLED": "true" if replica else "false", "CACHE_ENABLED": "true" if cache else "false"}
    if app_cpus:
        env["APP_CPUS"] = app_cpus
    run("docker compose up -d --no-deps " + " ".join(SERVERS), extra_env=env)
    wait_pool(set(SERVERS))
    time.sleep(3)


SHARD_SERVICES = ("shard-a", "shard-b")


def shard_psql(name: str, sql: str) -> str:
    return sh(["docker", "compose", "exec", "-T", name, "psql", "-U", "globus", "-d", "globus", "-Atc", sql], timeout=120)


def cleanup_shards() -> None:
    """ЛР7: замовлення k6-клієнтів лежать на шардах (в іншій БД, без FK), тож їх видаляємо окремо, за id клієнтів."""
    ids = psql("SELECT string_agg(id::text, ',') FROM customers WHERE name LIKE 'k6-%'").strip()
    if ids:
        for name in SHARD_SERVICES:
            shard_psql(name, f"DELETE FROM orders WHERE customer_id IN ({ids})")


def cleanup_test_data() -> None:
    """Видаляє дані, створені k6 (клієнти й кур'єри з префіксом k6-, їхні замовлення). Демо-дані не чіпає."""
    cleanup_shards()
    psql("DELETE FROM order_items WHERE order_id IN (SELECT o.id FROM orders o JOIN customers c ON c.id=o.customer_id "
         "WHERE c.name LIKE 'k6-%'); "
         "DELETE FROM orders WHERE customer_id IN (SELECT id FROM customers WHERE name LIKE 'k6-%'); "
         "DELETE FROM couriers WHERE name LIKE 'k6-%'; "
         "DELETE FROM customers WHERE name LIKE 'k6-%'; "
         "UPDATE couriers SET status='AVAILABLE' WHERE status='BUSY';")
    for table in ("orders", "order_items", "couriers", "customers"):
        psql(f"VACUUM ANALYZE {table}")


# ---------------------------------------------------------------- запуск одного прогону k6

STAGE_RE = re.compile(r"K6_STAGE (\S+) (\S+) (\d+)")


def run_scenario(sc: str, label: str, *, levels: str, stage_s: int, warmup_s: int, mode: str = "closed",
                 extra_env: dict | None = None, meta: dict | None = None, clean: bool = True,
                 flush: bool = True) -> Path:
    name = NAMES[sc]
    RESULTS.mkdir(exist_ok=True)
    env = {"RUN_LABEL": label, "LEVELS": levels, "STAGE_S": str(stage_s), "WARMUP_S": str(warmup_s), "MODE": mode}
    env.update(extra_env or {})
    if clean:
        cleanup_test_data()
    if flush:
        flush_cache()
    total = (warmup_s + 5 if warmup_s else 0) + len(levels.split(",")) * (stage_s + 5)
    print(f"\n{'=' * 78}\n{name} [{label}] mode={mode} levels={levels} stage={stage_s}s warmup={warmup_s}s"
          f"  (~{total // 60} хв {total % 60} с)\n{'=' * 78}", flush=True)

    cache_before = http_json("/cache/stats")
    sampler = Sampler()
    sampler.start()
    cmd = COMPOSE_K6 + ["run", "--rm", "--no-deps", "-T"]
    for k, v in env.items():
        cmd += ["-e", f"{k}={v}"]
    cmd += ["k6", "run", "--quiet", f"/scripts/{SCRIPTS[sc]}"]

    windows: dict[str, tuple[float, float]] = {}
    tail: list[str] = []
    proc = subprocess.Popen(cmd, cwd=ROOT, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
                            encoding="utf-8", errors="replace")
    assert proc.stdout is not None
    for line in proc.stdout:
        m = STAGE_RE.search(line)
        if m and m.group(1) == label:
            stage = m.group(2)
            t0 = int(m.group(3)) / 1000
            dur = warmup_s if stage == "warmup" else stage_s
            windows[stage] = (t0, t0 + dur)
            print(f"  > {datetime.now().strftime('%H:%M:%S')}  рівень {stage} ({dur} с)", flush=True)
            continue
        tail.append(line.rstrip())
        tail = tail[-40:]
        if line.strip() and "level=" not in line:
            print(line.rstrip(), flush=True)
    rc = proc.wait()
    sampler.stop()
    cache_after = http_json("/cache/stats")
    if rc != 0:
        raise RuntimeError(f"k6 завершився з кодом {rc}. Останні рядки:\n" + "\n".join(tail[-15:]))

    per_stage = {st: aggregate_stage(sampler.samples, a, b) for st, (a, b) in windows.items() if st != "warmup"}
    resources = {
        "scenario": name, "label": label, "mode": mode, "stage_s": stage_s, "warmup_s": warmup_s,
        "windows": {k: [round(a, 2), round(b, 2)] for k, (a, b) in windows.items()},
        "stages": per_stage, "cache_before": cache_before, "cache_after": cache_after,
        "config": meta or {}, "sample_interval_s": sampler.interval,
    }
    path = RESULTS / f"{name}__{label}.resources.json"
    path.write_text(json.dumps(resources, indent=2, ensure_ascii=False), encoding="utf-8")
    if clean:
        cleanup_test_data()
    print(f"  Результати: {RESULTS / (name + '__' + label + '.json')}", flush=True)
    return path


# ---------------------------------------------------------------- експерименти

def scenarios_of(args) -> list[str]:
    return [s.strip().lower() for s in args.scenarios.split(",") if s.strip().lower() in SCRIPTS]


def exp_baseline(args, prof) -> None:
    print("\n##### BASELINE: 3 екземпляри, кеш увімкнено")
    set_cache(True)
    set_instances(3)
    (RESULTS / "environment.json").write_text(json.dumps(collect_env(), indent=2, ensure_ascii=False), encoding="utf-8")
    meta = {"instances": 3, "cache": True, "algorithm": current_algorithm()}
    for sc in scenarios_of(args):
        run_scenario(sc, "baseline", levels=args.levels or prof["levels"], stage_s=args.stage_s or prof["stage_s"],
                     warmup_s=args.warmup_s if args.warmup_s is not None else prof["warmup_s"], meta=meta,
                     clean=not args.no_clean)


def exp_scale(args, prof) -> None:
    print("\n##### SCALING IMPACT: 1 / 2 / 3 екземпляри, однакове навантаження")
    set_cache(True)
    for n in (1, 2, 3):
        set_instances(n)
        for sc in [s for s in scenarios_of(args) if s in args.scale_scenarios]:
            run_scenario(sc, f"scale-{n}", levels=prof["scale_level"], stage_s=prof["scale_stage_s"],
                         warmup_s=prof["scale_warmup_s"],
                         meta={"instances": n, "cache": True, "algorithm": current_algorithm()},
                         clean=not args.no_clean)
    set_instances(3)


def exp_cache(args, prof) -> None:
    print("\n##### CACHING IMPACT (Scenario A): Disabled / Cold / Warm")
    set_instances(3)
    keys = str(prof["cache_keys"])
    common = dict(levels=prof["cache_level"], stage_s=prof["cache_stage_s"], extra_env={"KEYS": keys},
                  clean=not args.no_clean)
    set_cache(False)
    run_scenario("a", "cache-disabled", warmup_s=prof["cache_warmup_s"],
                 meta={"instances": 3, "cache": False}, **common)
    set_cache(True)
    run_scenario("a", "cache-cold", warmup_s=0, meta={"instances": 3, "cache": "cold"}, **common)  # flush усередині
    run_scenario("a", "cache-warm", warmup_s=prof["cache_warmup_s"], meta={"instances": 3, "cache": "warm"}, **common)


def exp_open(args, prof) -> None:
    print("\n##### OPEN MODEL (фіксований RPS): Scenario A")
    set_cache(True)
    set_instances(3)
    run_scenario("a", "open-model", levels=args.levels or prof["open_levels"], stage_s=args.stage_s or prof["stage_s"],
                 warmup_s=prof["warmup_s"], mode="open", meta={"instances": 3, "cache": True},
                 clean=not args.no_clean)


def set_shards(spec: str, app_cpus: str | None = None) -> None:
    """ЛР7: топологія шардів. "shard-a=1" — один вузол (Single Database Node), "shard-a=1,shard-b=2" — кластер.
    Обидві топології з однаковими вузлами (postgres:16-alpine, SHARD_CPUS на вузол) і чистими шардами."""
    names = [p.split("=")[0] for p in spec.split(",")]
    sh(["docker", "compose", "up", "-d", *SHARD_SERVICES], timeout=300, check=True)
    for name in SHARD_SERVICES:
        for _ in range(60):
            if shard_psql(name, "SELECT 1").strip() == "1":
                break
            time.sleep(1)
        shard_psql(name, "TRUNCATE orders CASCADE")
    for name in SHARD_SERVICES:
        if name not in names:
            sh(["docker", "compose", "stop", name], timeout=120)
    env = {"SHARDING_ENABLED": "true", "SHARDS": spec, "SHARD_STRATEGY": "customer-hash", "CACHE_ENABLED": "true"}
    if app_cpus:
        env["APP_CPUS"] = app_cpus
    run("docker compose up -d --no-deps " + " ".join(SERVERS), extra_env=env)
    wait_pool(set(SERVERS))
    deadline = time.time() + 120
    while time.time() < deadline:   # кожен екземпляр має бачити потрібну кількість шардів
        info = [http_json("/shards") for _ in range(2 * len(SERVERS))]
        if all(i and len(i["shards"]) == len(names) for i in info):
            break
        time.sleep(1)
    time.sleep(2)


SHARD_RUNS = [("b", "", "запис: 70% POST /orders + 30% геопозиція"),
              ("d", "local", "shard-local: GET /orders?customer_id"),
              ("d", "fanout", "cross-shard: GET /orders?restaurant_id")]


def exp_sharding(args, prof) -> None:
    """ЛР7, 2.6: Single Database Node (1 шард) vs Sharded Cluster (2 шарди), однакові вузли і навантаження."""
    print("\n##### SHARDING: 1 шард vs 2 шарди (customer-hash)")
    levels = args.levels or prof["shard_levels"]
    stage_s = args.stage_s or prof["shard_stage_s"]
    warmup_s = args.warmup_s if args.warmup_s is not None else prof["shard_warmup_s"]
    for spec, topo in (("shard-a=1", "shard1"), ("shard-a=1,shard-b=2", "shard2")):
        print(f"\n### Топологія: {spec}")
        set_shards(spec, app_cpus=args.app_cpus)
        for sc, query, _ in SHARD_RUNS:
            label = f"{topo}-{query}" if query else topo
            run_scenario(sc, label, levels=levels, stage_s=stage_s, warmup_s=warmup_s,
                         extra_env={"QUERY": query} if query else None,
                         meta={"shards": spec, "query": query or "write", "app_cpus": args.app_cpus},
                         clean=not args.no_clean)
    set_shards("shard-a=1,shard-b=2")
    summarize_sharding()


def summarize_sharding() -> Path:
    """Single Node vs Sharded Cluster -> results/sharding_perf.md (для README)."""
    lines: list[str] = []
    for sc, query, title in SHARD_RUNS:
        name = NAMES[sc]
        lab = {t: (f"{t}-{query}" if query else t) for t in ("shard1", "shard2")}
        runs = {}
        for t, label in lab.items():
            f, r = RESULTS / f"{name}__{label}.json", RESULTS / f"{name}__{label}.resources.json"
            if f.exists():
                runs[t] = (json.loads(read(f)), json.loads(read(r)) if r.exists() else {})
        if len(runs) < 2:
            continue
        one, two = runs["shard1"], runs["shard2"]
        lines += [f"#### {title} (`{name}`{', QUERY=' + query if query else ''})", "",
                  "| VUs | RPS: 1 шард | RPS: 2 шарди | Приріст | p95, мс: 1 / 2 | p99, мс: 1 / 2 | Помилки, %: 1 / 2 | "
                  "CPU shard-a: 1 / 2 | CPU shard-b | CPU основної БД: 1 / 2 |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        by = {st["stage"]: st for st in two[0]["stages"]}
        for st in one[0]["stages"]:
            t2 = by.get(st["stage"])
            if not t2:
                continue
            r1, r2 = one[1].get("stages", {}).get(st["stage"], {}), two[1].get("stages", {}).get(st["stage"], {})
            cpu = lambda res, svc: res.get("cpu_avg", {}).get(svc, "-")  # noqa: E731
            gain = (t2["rps"] / st["rps"] - 1) * 100 if st["rps"] else 0
            lines.append(f"| {st['level']} | {st['rps']:.0f} | {t2['rps']:.0f} | {gain:+.0f}% | {st['p95']:.0f} / {t2['p95']:.0f} | "
                         f"{st['p99']:.0f} / {t2['p99']:.0f} | {st['error_rate'] * 100:.1f} / {t2['error_rate'] * 100:.1f} | "
                         f"{cpu(r1, 'shard-a')} / {cpu(r2, 'shard-a')} | {cpu(r2, 'shard-b')} | {cpu(r1, 'db')} / {cpu(r2, 'db')} |")
        lines += ["", f"Точка насичення: 1 шард — {_saturation(one[0]['stages'])}; 2 шарди — {_saturation(two[0]['stages'])}.", ""]
    out = ROOT / "results" / "sharding_perf.md"
    out.parent.mkdir(exist_ok=True)
    out.write_text("\n".join(lines) + "\n" if lines else "_Немає результатів shard1 / shard2._\n", encoding="utf-8")
    print(f"\nПорівняльна таблиця: {out}\n" + "\n".join(lines))
    return out


def exp_replication(args, prof) -> None:
    """ЛР6, 2.6: Read Scaling Impact. Однакове навантаження на дві топології СУБД.

    Кеш вимкнено: інакше читання обслуговує Redis і БД майже не працює (ЛР4/ЛР5), а вимірювати треба саме БД.
    APP_CPUS піднято (за замовчуванням 1.0 на екземпляр), щоб обмеженням був шар даних, а не CPU застосунку;
    в обох топологіях він однаковий, тож порівняння чесне.
    """
    print("\n##### READ SCALING IMPACT: Single Primary vs Primary + Replica (кеш вимкнено)")
    levels = args.levels or prof["repl_levels"]
    stage_s = args.stage_s or prof["repl_stage_s"]
    warmup_s = args.warmup_s if args.warmup_s is not None else prof["repl_warmup_s"]
    scen = [x.strip() for x in args.repl_scenarios.split(",") if x.strip() in SCRIPTS]
    for replica, label in ((False, "repl-single"), (True, "repl-replica")):
        print(f"\n### Топологія: {'Primary + Replica' if replica else 'Single Primary'}")
        set_topology(replica=replica, cache=False, app_cpus=args.app_cpus)
        for sc in scen:
            run_scenario(sc, label, levels=levels, stage_s=stage_s, warmup_s=warmup_s,
                         meta={"instances": 3, "cache": False, "replica": replica, "app_cpus": args.app_cpus},
                         clean=not args.no_clean, flush=False)
    set_topology(replica=True, cache=True)
    summarize_replication(scen)


def _saturation(stages: list[dict]) -> str:
    """Точка насичення: найменший рівень, на якому RPS >= 95% від піку (далі ріст навантаження дає лише затримку)."""
    if not stages:
        return "-"
    peak = max(st["rps"] for st in stages)
    for st in stages:
        if st["rps"] >= 0.95 * peak:
            return f"{st['level']} VUs (~{peak:.0f} RPS)"
    return "-"


def summarize_replication(scen: list[str] | None = None) -> Path:
    """Порівняльна таблиця Single Primary vs Primary + Replica -> results/replication_perf.md (для README)."""
    lines: list[str] = []
    for sc in scen or ["a"]:
        name = NAMES[sc]
        runs = {}
        for label in ("repl-single", "repl-replica"):
            f = RESULTS / f"{name}__{label}.json"
            r = RESULTS / f"{name}__{label}.resources.json"
            if f.exists():
                runs[label] = (json.loads(read(f)), json.loads(read(r)) if r.exists() else {})
        if len(runs) < 2:
            continue
        single, repl = runs["repl-single"], runs["repl-replica"]
        lines += [f"#### {name}", "",
                  "| VUs | RPS: Single | RPS: +Replica | Приріст | p95, мс: Single / +Replica | "
                  "p99, мс: Single / +Replica | Помилки, %: Single / +Replica | CPU Primary, %: Single / +Replica | "
                  "CPU Replica, % | Транзакцій/с на Primary: Single / +Replica |",
                  "|---|---|---|---|---|---|---|---|---|---|"]
        by_level = {st["stage"]: st for st in repl[0]["stages"]}
        for st in single[0]["stages"]:
            rp = by_level.get(st["stage"])
            if not rp:
                continue
            rs_s = single[1].get("stages", {}).get(st["stage"], {})
            rs_r = repl[1].get("stages", {}).get(st["stage"], {})
            cpu = lambda res, svc: res.get("cpu_avg", {}).get(svc, "-")  # noqa: E731
            gain = (rp["rps"] / st["rps"] - 1) * 100 if st["rps"] else 0
            lines.append(
                f"| {st['level']} | {st['rps']:.0f} | {rp['rps']:.0f} | {gain:+.0f}% | {st['p95']:.0f} / {rp['p95']:.0f} | "
                f"{st['p99']:.0f} / {rp['p99']:.0f} | {st['error_rate'] * 100:.1f} / {rp['error_rate'] * 100:.1f} | "
                f"{cpu(rs_s, 'db')} / {cpu(rs_r, 'db')} | {cpu(rs_r, 'db-replica')} | "
                f"{rs_s.get('db_tx_per_s', '-')} / {rs_r.get('db_tx_per_s', '-')} |")
        lines += ["", f"Точка насичення: Single Primary — {_saturation(single[0]['stages'])}; "
                      f"Primary + Replica — {_saturation(repl[0]['stages'])}.", ""]
    out_dir = ROOT / "results"
    out_dir.mkdir(exist_ok=True)
    path = out_dir / "replication_perf.md"
    path.write_text("\n".join(lines) + "\n" if lines else "_Немає результатів repl-single / repl-replica._\n",
                    encoding="utf-8")
    print(f"\nПорівняльна таблиця: {path}\n" + "\n".join(lines))
    return path


def do_report(args) -> None:
    import report  # noqa: WPS433
    report.main(["--update-readme"] if args.update_readme else [])


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("command", choices=["check", "baseline", "scale", "cache", "open", "all", "report",
                                        "replication", "replication-report", "sharding", "sharding-report"])
    ap.add_argument("--quick", action="store_true", help="короткий пробний прогін")
    ap.add_argument("--scenarios", default="a,b,c")
    ap.add_argument("--scale-scenarios", default="a,b,c", help="які сценарії проганяти в експерименті scale")
    ap.add_argument("--levels", default="")
    ap.add_argument("--stage-s", type=int, default=0)
    ap.add_argument("--warmup-s", type=int, default=None)
    ap.add_argument("--no-clean", "--keep-data", dest="no_clean", action="store_true",
                    help="не видаляти тестові дані (клієнти/кур'єри/замовлення k6) після прогону")
    ap.add_argument("--repl-scenarios", default="a", help="(replication) які сценарії порівнювати")
    ap.add_argument("--app-cpus", default="1.0", help="(replication, sharding) CPU на екземпляр застосунку")
    ap.add_argument("--update-readme", action="store_true", help="(report) вставити звіт у README між маркерами")
    args = ap.parse_args()
    prof = QUICK if args.quick else FULL
    os.chdir(ROOT)

    if args.command == "report":
        return do_report(args)
    if args.command == "sharding-report":
        summarize_sharding()
        return
    if args.command == "replication-report":
        summarize_replication([x.strip() for x in args.repl_scenarios.split(",")])
        return
    if not check_env():
        sys.exit("\nСередовище не готове (див. вище).")
    if args.command == "check":
        return
    started = time.time()
    try:
        if args.command in ("baseline", "all"):
            exp_baseline(args, prof)
        if args.command in ("scale", "all"):
            exp_scale(args, prof)
        if args.command in ("cache", "all"):
            exp_cache(args, prof)
        if args.command in ("open", "all"):
            exp_open(args, prof)
        if args.command == "replication":
            exp_replication(args, prof)
        if args.command == "sharding":
            exp_sharding(args, prof)
    finally:
        # Повертаємо стенд у стан за замовчуванням: 3 екземпляри, кеш увімкнено.
        try:
            set_cache(True)
            set_instances(3)
        except Exception as exc:  # noqa: BLE001
            print(f"Увага: не вдалося відновити стенд автоматично: {exc}")
    print(f"\nГотово за {int(time.time() - started) // 60} хв. Побудова звіту: python load-tests/run_suite.py report")
    if args.command == "all":
        do_report(args)


if __name__ == "__main__":
    main()
