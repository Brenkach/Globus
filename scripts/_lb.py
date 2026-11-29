"""Спільні функції для експериментів ЛР3 (лише стандартна бібліотека Python 3.9+).

Працює однаково на macOS, Linux і Windows. Усі запити йдуть ТІЛЬКИ через балансувальник.
"""

from __future__ import annotations

import csv
import json
import io
import math
import os
import re
import shlex
import subprocess
import threading
import time
import urllib.error
import urllib.request
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
RESULTS_DIR = ROOT / "results"
LB_URL = os.environ.get("LB_URL", "http://localhost:8000")
STATS_URL = os.environ.get("STATS_URL", "http://localhost:8404/;csv")
LB_CONFIG = Path(os.environ.get("LB_CONFIG", str(ROOT / "haproxy" / "haproxy.cfg")))
BACKEND = "globus_api"
SERVERS = os.environ.get("LB_SERVERS", "app1,app2,app3").split(",")
DEFAULT_PATH = "/restaurants?lat=50.445&lng=30.52"

# Команди керування середовищем. Можна перевизначити змінними оточення (напр. для запуску без Docker).
RELOAD_CMD = os.environ.get("LB_RELOAD_CMD", "docker compose kill -s HUP lb")
STOP_CMD = os.environ.get("STOP_CMD", "docker compose stop {name}")
KILL_CMD = os.environ.get("KILL_CMD", "docker compose kill {name}")
START_CMD = os.environ.get("START_CMD", "docker compose start {name}")
# ЛР4: очистити кеш (усі ключі) перед експериментом.
FLUSH_CMD = os.environ.get("FLUSH_CMD", "docker compose exec -T redis redis-cli FLUSHDB")
# Перестворити екземпляр із затримкою: змінна APPn_DELAY_MS підставляється в docker-compose.yml.
DELAY_CMD = os.environ.get("DELAY_CMD", "docker compose up -d --no-deps {name}")


# ---------------------------------------------------------------- керування середовищем

def run(cmd: str, extra_env: dict | None = None, check: bool = True) -> str:
    env = dict(os.environ, **(extra_env or {}))
    res = subprocess.run(shlex.split(cmd), cwd=ROOT, env=env, capture_output=True, text=True)
    if check and res.returncode != 0:
        raise RuntimeError(f"Команда завершилась з помилкою: {cmd}\n{res.stderr.strip()}")
    return res.stdout


def stop(name: str) -> None:
    run(STOP_CMD.format(name=name))


def kill(name: str) -> None:
    run(KILL_CMD.format(name=name))


def start(name: str) -> None:
    run(START_CMD.format(name=name))


def flush_cache() -> None:
    run(FLUSH_CMD)


def set_delay(name: str, delay_ms: int) -> None:
    """Перестворює екземпляр з ARTIFICIAL_DELAY_MS = delay_ms."""
    var = f"{name.upper()}_DELAY_MS"
    run(DELAY_CMD.format(name=name, delay=delay_ms), extra_env={var: str(delay_ms)})


# ---------------------------------------------------------------- конфігурація балансувальника

ALGORITHMS = {
    "roundrobin": "Round Robin: по черзі на кожен вузол",
    "leastconn": "Least Connections: на вузол з найменшою кількістю активних з'єднань",
    "weighted": "Weighted Round Robin: по черзі, пропорційно вагам вузлів",
    "source": "IP Hash: вузол визначається хешем IP клієнта (прив'язка клієнта до вузла)",
}

POOL_RE = re.compile(r"(    # >>> POOL[^\n]*\n)(.*?)(    # <<< POOL)", re.S)


def render_pool(algorithm: str, weights: list[int] | None = None) -> str:
    balance = {"weighted": "roundrobin"}.get(algorithm, algorithm)
    lines = [f"    balance {balance}"]
    if algorithm == "source":
        lines.append("    hash-type consistent")
    for i, name in enumerate(SERVERS):
        line = f"    server {name} {name}:8000"
        if algorithm == "weighted":
            w = (weights or [3, 1, 1])[i]
            line += f" weight {w}"
        lines.append(line)
    return "\n".join(lines) + "\n"


def switch_algorithm(algorithm: str, weights: list[int] | None = None) -> None:
    """Переписує блок POOL у haproxy.cfg і робить безперервний reload (без розриву з'єднань)."""
    if algorithm not in ALGORITHMS:
        raise ValueError(f"Невідомий алгоритм {algorithm}. Доступні: {', '.join(ALGORITHMS)}")
    text = LB_CONFIG.read_text(encoding="utf-8")
    new, n = POOL_RE.subn(lambda m: m.group(1) + render_pool(algorithm, weights) + m.group(3), text)
    if n != 1:
        raise RuntimeError("У haproxy.cfg не знайдено маркерів '# >>> POOL' / '# <<< POOL'")
    # Пишемо в той самий файл (той самий inode), щоб зміна була видна в контейнері.
    with open(LB_CONFIG, "w", encoding="utf-8", newline="\n") as f:
        f.write(new)
    run(RELOAD_CMD)
    time.sleep(1.5)


def current_algorithm() -> str:
    m = POOL_RE.search(LB_CONFIG.read_text(encoding="utf-8"))
    body = m.group(2) if m else ""
    if "weight" in body:
        return "weighted"
    bal = re.search(r"balance (\w+)", body)
    return bal.group(1) if bal else "?"


# ---------------------------------------------------------------- статистика HAProxy

def pool_status() -> dict[str, str]:
    """Стан кожного вузла з точки зору балансувальника: UP, DOWN, MAINT..."""
    with urllib.request.urlopen(STATS_URL, timeout=3) as resp:
        raw = resp.read().decode()
    rows = csv.DictReader(io.StringIO(raw.lstrip("# ")))
    return {r["svname"]: r["status"] for r in rows
            if r["pxname"] == BACKEND and r["svname"] not in ("FRONTEND", "BACKEND")}


def wait_pool(expected_up: set[str], timeout: float = 90) -> None:
    """Чекає, поки health checks покажуть UP рівно для expected_up."""
    deadline = time.time() + timeout
    last = {}
    while time.time() < deadline:
        try:
            last = pool_status()
            up = {n for n, s in last.items() if s.startswith("UP")}
            if up == expected_up:
                return
        except (urllib.error.URLError, OSError, KeyError):
            pass
        time.sleep(1)
    raise RuntimeError(f"Пул не прийшов до стану {sorted(expected_up)} за {timeout} с, зараз: {last}")


# ---------------------------------------------------------------- навантаження

@dataclass
class Sample:
    t: float          # секунда від початку тесту
    status: int       # HTTP-код; 0 = мережева помилка (клієнт не отримав відповіді)
    instance: str
    latency: float    # секунди
    cache: str = ""   # ЛР4: значення X-Cache (HIT / MISS / BYPASS)


@dataclass
class LoadResult:
    samples: list[Sample] = field(default_factory=list)
    duration: float = 0.0

    @property
    def ok(self) -> list[Sample]:
        return [s for s in self.samples if 200 <= s.status < 400]

    @property
    def errors_5xx(self) -> int:
        return sum(1 for s in self.samples if s.status >= 500)

    @property
    def errors_net(self) -> int:
        return sum(1 for s in self.samples if s.status == 0)

    @property
    def rps(self) -> float:
        return len(self.ok) / self.duration if self.duration else 0.0

    def percentile(self, p: float) -> float:
        lat = sorted(s.latency for s in self.ok)
        if not lat:
            return 0.0
        k = max(0, min(len(lat) - 1, math.ceil(p / 100 * len(lat)) - 1))  # nearest-rank
        return lat[k] * 1000

    def distribution(self) -> Counter:
        return Counter(s.instance for s in self.ok)

    def distribution_str(self) -> str:
        dist, total = self.distribution(), len(self.ok) or 1
        return ", ".join(f"{k}: {v} ({v * 100 / total:.0f}%)" for k, v in sorted(dist.items()))


def request_full(url: str, method: str = "GET", body: bytes | None = None,
                 timeout: float = 15, headers: dict | None = None) -> tuple[int, dict, bytes]:
    """(статус, заголовки в нижньому регістрі, тіло). Статус 0 = мережева помилка."""
    req = urllib.request.Request(url, data=body, method=method,
                                 headers={"Connection": "close", "Content-Type": "application/json",
                                          **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
    except urllib.error.HTTPError as e:
        hdrs = {k.lower(): v for k, v in e.headers.items()} if e.headers else {}
        return e.code, hdrs, e.read()
    except (urllib.error.URLError, OSError):
        return 0, {}, b""


def one_request(url: str, timeout: float = 15) -> tuple[int, str]:
    status, hdrs, _ = request_full(url, timeout=timeout)
    return status, hdrs.get("x-instance-id", "-" if status == 0 else "?")


def run_load(path: str = DEFAULT_PATH, concurrency: int = 20, duration: float = 15,
             on_tick=None) -> LoadResult:
    """Закритий цикл: concurrency клієнтів безперервно шлють запити протягом duration секунд."""
    url = LB_URL + path
    result = LoadResult()
    lock = threading.Lock()
    t0 = time.perf_counter()
    deadline = t0 + duration

    def worker() -> None:
        while time.perf_counter() < deadline:
            start_t = time.perf_counter()
            status, hdrs, _ = request_full(url)
            end_t = time.perf_counter()
            inst = hdrs.get("x-instance-id", "-" if status == 0 else "?")
            with lock:
                result.samples.append(Sample(start_t - t0, status, inst, end_t - start_t,
                                             hdrs.get("x-cache", "")))

    ticker = None
    if on_tick:
        def tick_loop() -> None:
            sec = 0
            while time.perf_counter() < deadline:
                time.sleep(max(0.0, t0 + sec + 1 - time.perf_counter()))
                sec += 1
                on_tick(sec)
        ticker = threading.Thread(target=tick_loop, daemon=True)
        ticker.start()

    with ThreadPoolExecutor(max_workers=concurrency) as pool:
        for _ in range(concurrency):
            pool.submit(worker)
    result.duration = time.perf_counter() - t0
    return result


def summary_row(label: str, r: LoadResult) -> str:
    return (f"| {label} | {len(r.samples)} | {r.rps:.1f} | {r.percentile(50):.0f} | {r.percentile(95):.0f} | "
            f"{r.percentile(99):.0f} | {r.errors_5xx + r.errors_net} | {r.distribution_str()} |")


SUMMARY_HEADER = ("| Конфігурація | Запитів | RPS | p50, мс | p95, мс | p99, мс | Помилки | Розподіл по вузлах |\n"
                  "|---|---|---|---|---|---|---|---|")


def docker_cpu_snapshot() -> dict[str, str]:
    """CPU кожного контейнера проєкту в момент виклику (для аналізу вузьких місць)."""
    try:
        out = run('docker stats --no-stream --format "{{.Name}};{{.CPUPerc}}"', check=False)
    except FileNotFoundError:
        return {}
    snap = {}
    for line in out.splitlines():
        name, _, cpu = line.partition(";")
        if name.startswith("globus-"):
            snap[name.replace("globus-", "").rsplit("-", 1)[0]] = cpu
    return snap


def save_results(name: str, markdown: str) -> Path:
    RESULTS_DIR.mkdir(exist_ok=True)
    path = RESULTS_DIR / f"{name}.md"
    path.write_text(markdown, encoding="utf-8")
    return path


# ---------------------------------------------------------------- ЛР6: SQL на вузлах БД

PRIMARY_PSQL = os.environ.get("PRIMARY_PSQL", "docker compose exec -T db psql -U globus -d globus -Atc")
REPLICA_PSQL = os.environ.get("REPLICA_PSQL", "docker compose exec -T db-replica psql -U globus -d globus -Atc")


def primary_sql(sql: str) -> str:
    return subprocess.run(shlex.split(PRIMARY_PSQL) + [sql], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout.strip()


def replica_sql(sql: str) -> str:
    return subprocess.run(shlex.split(REPLICA_PSQL) + [sql], cwd=ROOT, capture_output=True, text=True,
                          encoding="utf-8", errors="replace").stdout.strip()


def replica_sql_error(sql: str) -> str:
    """Текст помилки, з якою репліка відхилила запит (порожньо, якщо прийняла)."""
    out = subprocess.run(shlex.split(REPLICA_PSQL) + [sql], cwd=ROOT, capture_output=True, text=True,
                         encoding="utf-8", errors="replace")
    return next((ln.strip() for ln in out.stderr.splitlines() if "ERROR" in ln), "")


def set_replica_delay(seconds: float) -> None:
    """Синтетична затримка реплікації: репліка застосовує WAL не раніше ніж через N секунд після коміту.
    ALTER SYSTEM працює і на standby; pg_reload_conf() застосовує без перезапуску."""
    for sql in (f"ALTER SYSTEM SET recovery_min_apply_delay = '{int(seconds * 1000)}ms'", "SELECT pg_reload_conf()"):
        out = subprocess.run(shlex.split(REPLICA_PSQL) + [sql], cwd=ROOT, capture_output=True, text=True,
                             encoding="utf-8", errors="replace")
        if out.returncode != 0:
            raise RuntimeError(f"Не вдалося виконати на репліці: {sql}\n{out.stderr.strip()}")


# ---------------------------------------------------------------- ЛР7: шарди

SHARD_NAMES = os.environ.get("SHARD_NAMES", "shard-a,shard-b").split(",")
SHARD_PSQL = os.environ.get("SHARD_PSQL", "docker compose exec -T {name} psql -U globus -d globus -Atc")
# Перестворити екземпляри застосунку з іншою конфігурацією шардингу (змінні підставляються в docker-compose.yml).
SHARD_RECONFIG_CMD = os.environ.get("SHARD_RECONFIG_CMD", "docker compose up -d --no-deps app1 app2 app3")


def shard_sql(name: str, sql: str) -> str:
    out = subprocess.run(shlex.split(SHARD_PSQL.format(name=name)) + [sql], cwd=ROOT, capture_output=True,
                         text=True, encoding="utf-8", errors="replace")
    return out.stdout.strip()


def truncate_shards() -> None:
    for name in SHARD_NAMES:
        shard_sql(name, "TRUNCATE orders CASCADE")


def reconfigure_sharding(strategy: str | None = None, shards: str | None = None) -> None:
    env = {}
    if strategy:
        env["SHARD_STRATEGY"] = strategy
    if shards:
        env["SHARDS"] = shards
    run(SHARD_RECONFIG_CMD, extra_env=env)
    # Після перестворення HAProxy ще кілька секунд може вважати старі екземпляри живими, тож чекаємо,
    # поки кілька відповідей поспіль (round-robin по всіх екземплярах) покажуть нову конфігурацію.
    want_n = len(shards.split(",")) if shards else None
    ok, deadline = 0, time.time() + 120
    while ok < 3 * len(SERVERS) and time.time() < deadline:
        status, _, body = request_full(LB_URL + "/shards", timeout=5)
        good = False
        if status == 200:
            info = json.loads(body)
            good = ((strategy is None or info["strategy"] == strategy)
                    and (want_n is None or len(info["shards"]) == want_n))
        ok = ok + 1 if good else 0
        time.sleep(0.3)
    if ok < 3 * len(SERVERS):
        raise RuntimeError(f"Екземпляри не перейшли на стратегію {strategy} / шарди {shards} за 120 с")
    wait_pool(set(SERVERS))
    time.sleep(1)


def svg_bars(path: Path, title: str, groups: list[str], series: dict[str, list[float]], unit: str = "",
             width: int = 760, height: int = 360) -> Path:
    """Простий згрупований стовпчиковий графік у SVG (без залежностей)."""
    colors = ["#3b82f6", "#f59e0b", "#10b981", "#ef4444", "#8b5cf6"]
    left, right, top, bottom = 60, 20, 50, 70
    pw, ph = width - left - right, height - top - bottom
    vmax = max([v for vals in series.values() for v in vals] + [1e-9]) * 1.15
    gw = pw / max(1, len(groups))
    bw = gw * 0.7 / max(1, len(series))
    el = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{width}" height="{height}" '
          f'font-family="sans-serif" font-size="12">',
          f'<rect width="100%" height="100%" fill="#ffffff"/>',
          f'<text x="{width / 2}" y="22" text-anchor="middle" font-size="15" font-weight="bold">{title}</text>']
    for i in range(5):
        y = top + ph - ph * i / 4
        el.append(f'<line x1="{left}" y1="{y:.1f}" x2="{width - right}" y2="{y:.1f}" stroke="#e5e7eb"/>')
        el.append(f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end" fill="#6b7280">{vmax * i / 4:.0f}{unit}</text>')
    for gi, g in enumerate(groups):
        for si, (name, vals) in enumerate(series.items()):
            v = vals[gi]
            h = ph * v / vmax
            x = left + gi * gw + gw * 0.15 + si * bw
            el.append(f'<rect x="{x:.1f}" y="{top + ph - h:.1f}" width="{bw - 2:.1f}" height="{h:.1f}" '
                      f'fill="{colors[si % len(colors)]}"/>')
            el.append(f'<text x="{x + bw / 2 - 1:.1f}" y="{top + ph - h - 4:.1f}" text-anchor="middle" '
                      f'font-size="10">{v:.0f}</text>')
        el.append(f'<text x="{left + gi * gw + gw / 2:.1f}" y="{top + ph + 18}" text-anchor="middle">{g}</text>')
    for si, name in enumerate(series):
        x = left + si * 170
        el.append(f'<rect x="{x}" y="{height - 26}" width="12" height="12" fill="{colors[si % len(colors)]}"/>')
        el.append(f'<text x="{x + 18}" y="{height - 16}">{name}</text>')
    el.append("</svg>")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(el), encoding="utf-8")
    return path
