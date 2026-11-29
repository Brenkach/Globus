#!/usr/bin/env python3
"""Генератор звіту ЛР5: таблиці, SVG-графіки, аналіз точки насичення і картка System Performance Baseline.

Читає load-tests/results/*.json (результати k6 + *.resources.json від run_suite.py), пише:
    load-tests/results/REPORT.md       повний звіт
    load-tests/results/chart_*.svg     графіки (без залежностей: чисті SVG)
З --update-readme вставляє звіт у README.md між маркерами <!-- LAB5:report --> ... <!-- /LAB5:report -->.

    python load-tests/report.py
    python load-tests/report.py --slo-p95 500 --slo-err 1 --update-readme
"""

from __future__ import annotations

import argparse
import html
import json
from pathlib import Path

HERE = Path(__file__).resolve().parent
RESULTS = HERE / "results"
README = HERE.parent / "README.md"

TITLES = {
    "scenario_a_read": "Scenario A: Read-Intensive (геопошук, меню, картка ресторану)",
    "scenario_b_write": "Scenario B: Write-Intensive (створення замовлень + геопозиції кур'єрів)",
    "scenario_c_workflow": "Scenario C: Complex Workflow (пошук → замовлення → кур'єр → доставка)",
}
SHORT = {"scenario_a_read": "A", "scenario_b_write": "B", "scenario_c_workflow": "C"}
COLORS = ["#2563eb", "#16a34a", "#dc2626", "#9333ea", "#ea580c"]


# ---------------------------------------------------------------- завантаження

def load_runs() -> dict[tuple[str, str], dict]:
    runs: dict[tuple[str, str], dict] = {}
    for f in sorted(RESULTS.glob("*__*.json")):
        if f.name.endswith(".resources.json"):
            continue
        k6 = json.loads(f.read_text(encoding="utf-8"))
        res_file = f.with_name(f.stem + ".resources.json")
        res = json.loads(res_file.read_text(encoding="utf-8")) if res_file.exists() else {}
        runs[(k6["scenario"], k6["label"])] = {"k6": k6, "res": res}
    return runs


def load_env() -> dict:
    f = RESULTS / "environment.json"
    return json.loads(f.read_text(encoding="utf-8")) if f.exists() else {}


# ---------------------------------------------------------------- SVG-графіки

def line_chart(path: Path, title: str, xlabels: list[str], series: dict[str, list[float]], ylabel: str,
               xlabel: str) -> None:
    w, h, ml, mr, mt, mb = 720, 380, 72, 150, 46, 58
    pw, ph = w - ml - mr, h - mt - mb
    ymax = max((v for vals in series.values() for v in vals), default=1) or 1
    ymax *= 1.12
    n = len(xlabels)

    def px(i: int) -> float:
        return ml + (pw * i / (n - 1) if n > 1 else pw / 2)

    def py(v: float) -> float:
        return mt + ph - ph * v / ymax

    out = [f'<svg xmlns="http://www.w3.org/2000/svg" width="{w}" height="{h}" viewBox="0 0 {w} {h}" '
           f'font-family="Arial, Helvetica, sans-serif" font-size="12">',
           f'<rect width="{w}" height="{h}" fill="white"/>',
           f'<text x="{w / 2}" y="24" text-anchor="middle" font-size="15" font-weight="bold">{html.escape(title)}</text>']
    for k in range(6):
        v = ymax * k / 5
        y = py(v)
        out.append(f'<line x1="{ml}" y1="{y:.1f}" x2="{ml + pw}" y2="{y:.1f}" stroke="#e5e7eb"/>')
        out.append(f'<text x="{ml - 8}" y="{y + 4:.1f}" text-anchor="end" fill="#374151">{v:.4g}</text>')
    for i, lab in enumerate(xlabels):
        out.append(f'<text x="{px(i):.1f}" y="{mt + ph + 20}" text-anchor="middle" fill="#374151">{html.escape(lab)}</text>')
    out.append(f'<line x1="{ml}" y1="{mt}" x2="{ml}" y2="{mt + ph}" stroke="#6b7280"/>')
    out.append(f'<line x1="{ml}" y1="{mt + ph}" x2="{ml + pw}" y2="{mt + ph}" stroke="#6b7280"/>')
    out.append(f'<text x="{ml + pw / 2}" y="{h - 14}" text-anchor="middle" fill="#374151">{html.escape(xlabel)}</text>')
    out.append(f'<text x="18" y="{mt + ph / 2}" text-anchor="middle" fill="#374151" '
               f'transform="rotate(-90 18 {mt + ph / 2})">{html.escape(ylabel)}</text>')
    for idx, (name, vals) in enumerate(series.items()):
        color = COLORS[idx % len(COLORS)]
        pts = " ".join(f"{px(i):.1f},{py(v):.1f}" for i, v in enumerate(vals))
        out.append(f'<polyline points="{pts}" fill="none" stroke="{color}" stroke-width="2.2"/>')
        for i, v in enumerate(vals):
            out.append(f'<circle cx="{px(i):.1f}" cy="{py(v):.1f}" r="3.6" fill="{color}"/>')
        ly = mt + 14 + idx * 20
        out.append(f'<line x1="{ml + pw + 16}" y1="{ly}" x2="{ml + pw + 40}" y2="{ly}" stroke="{color}" stroke-width="2.2"/>')
        out.append(f'<text x="{ml + pw + 46}" y="{ly + 4}" fill="#111827">{html.escape(name)}</text>')
    out.append("</svg>")
    path.write_text("\n".join(out), encoding="utf-8")


# ---------------------------------------------------------------- аналіз

def fmt(x: float | None, nd: int = 1) -> str:
    return "n/a" if x is None else f"{x:.{nd}f}"


def analyze(stages: list[dict], slo_p95: float, slo_err: float) -> dict:
    peak = max(s["rps"] for s in stages)
    sat_i = next(i for i, s in enumerate(stages) if s["rps"] >= 0.95 * peak)
    reached = sat_i < len(stages) - 1   # плато видно: пік досягнуто раніше за останній рівень
    err_i = next((i for i, s in enumerate(stages) if s["error_rate"] * 100 >= 1.0), None)
    stable = [s for s in stages if s["p95"] <= slo_p95 and s["error_rate"] * 100 <= slo_err]
    best = max(stable, key=lambda s: s["rps"]) if stable else None
    return {"peak": peak, "sat_i": sat_i, "sat": stages[sat_i], "reached": reached, "err_i": err_i,
            "stable": best}


def pool_capacity(env: dict, instances: int) -> int | None:
    per = env.get("db_pool_capacity_per_instance")
    return per * instances if per else None


def bottleneck(res_stage: dict, env: dict, instances: int) -> tuple[str, list[str]]:
    """Кандидат на первинне вузьке місце за ресурсами на рівні насичення. Повертає (висновок, докази)."""
    if not res_stage:
        return "не визначено (немає даних про ресурси: запускайте через run_suite.py)", []
    cpu = res_stage.get("cpu_avg", {})
    ncpu = env.get("host_cpus")
    app_cpus = env.get("app_cpus_per_instance") or 0.5
    apps = [v for k, v in cpu.items() if k.startswith("app")]
    app_util = (sum(apps) / len(apps)) / (app_cpus * 100) if apps else None
    db_cpu = cpu.get("db")
    total = res_stage.get("total_cpu_avg")
    host_util = total / (ncpu * 100) if total and ncpu else None
    conns, cap = res_stage.get("db_conns_max"), pool_capacity(env, instances)
    evidence = []
    if app_util is not None:
        evidence.append(f"CPU екземплярів застосунку: {app_util * 100:.0f}% від квоти {app_cpus} CPU")
    if db_cpu is not None:
        evidence.append(f"CPU контейнера БД: {db_cpu:.0f}% (100% = одне ядро)")
    if host_util is not None:
        evidence.append(f"завантаження CPU хоста контейнерами: {host_util * 100:.0f}% ({ncpu} ядер, разом з k6)")
    if conns is not None and cap:
        evidence.append(f"підключень до БД: макс. {conns} із {cap} можливих у пулах")
    if host_util is not None and host_util >= 0.85:
        return ("CPU хоста (спільна машина): генератор навантаження і SUT конкурують за ядра; "
                "результати на цій точці занижені"), evidence
    if app_util is not None and app_util >= 0.9:
        return f"CPU-квота екземплярів застосунку ({app_cpus} CPU на екземпляр): обчислювальний шар насичений", evidence
    if conns is not None and cap and conns >= 0.9 * cap:
        return "вичерпання пулу підключень до БД (DB Connection Pool Exhaustion)", evidence
    if db_cpu is not None and ncpu and db_cpu >= 0.6 * ncpu * 100:
        return "CPU контейнера БД (PostgreSQL)", evidence
    return "чіткого ресурсного обмеження не виявлено: перевірте блокування в БД та мережу (див. докази)", evidence


# ---------------------------------------------------------------- побудова звіту

def build(slo_p95: float, slo_err: float, img: str) -> str:
    runs = load_runs()
    env = load_env()
    out: list[str] = []
    cards: list[dict] = []

    out += ["## Лабораторна робота № 5: Навантажувальне тестування та Performance Baseline", ""]
    out += ["### 1. Специфікація тестового середовища (Baseline Environment)", ""]
    if env:
        rows = [
            ("Дата прогону", env.get("date")), ("ОС хоста", env.get("os")),
            ("Ресурси Docker-хоста", f"{env.get('host_cpus')} CPU, {env.get('host_mem_gib')} GiB RAM"),
            ("Backend-екземпляри", f"3 × FastAPI/uvicorn, кожен обмежений {env.get('app_cpus_per_instance')} CPU "
                                   f"(для експерименту scale: 1 / 2 / 3)"),
            ("Пул підключень до БД", f"{env.get('db_pool_per_instance')} на екземпляр"),
            ("Балансувальник", env.get("lb")), ("База даних", env.get("db")),
            ("Redis-кеш", f"{env.get('redis')}; {env.get('cache_default')}"),
            ("Генератор навантаження", f"k6 ({env.get('k6_image')}) у окремому контейнері, ліміт {env.get('k6_cpus')} CPU, "
                                       "у тій самій Docker-мережі"),
        ]
        out += ["| Параметр | Значення |", "|---|---|"] + [f"| {k} | {v} |" for k, v in rows] + [""]
    else:
        out += ["_Немає environment.json: запустіть `python load-tests/run_suite.py baseline`._", ""]
    out += ["Профіль навантаження: Warm-up (ініціалізація пулів, DNS, кешу) → ступені VUs у закритій моделі "
            "(кожен рівень в окремому сценарії k6 з власним тегом, метрики рахуються окремо). "
            "Дані прогону детерміновані: SEED фіксує послідовності запитів кожного VU, ключовий простір кешу "
            "будується за сіткою координат, тестові дані видаляються після кожного прогону.", ""]

    # --- baseline
    out += ["### 2. Результати baseline за сценаріями", ""]
    for sc, title in TITLES.items():
        run = runs.get((sc, "baseline"))
        if not run:
            continue
        k6, res = run["k6"], run["res"]
        stages = k6["stages"]
        a = analyze(stages, slo_p95, slo_err)
        out += [f"#### {title}", "",
                f"| {k6['unit']} | Throughput, req/s | Avg, мс | p50, мс | p95, мс | p99, мс | p99/p50 | Error rate, % |",
                "|---|---|---|---|---|---|---|---|"]
        for s in stages:
            ratio = s["p99"] / s["p50"] if s["p50"] else 0
            out.append(f"| {s['level']} | {s['rps']:.1f} | {s['avg']:.1f} | {s['p50']:.1f} | {s['p95']:.1f} | "
                       f"{s['p99']:.1f} | {ratio:.1f} | {s['error_rate'] * 100:.2f} |")
        xs = [str(s["level"]) for s in stages]
        base = RESULTS / f"chart_{sc}"
        line_chart(Path(str(base) + "_throughput.svg"), f"{SHORT[sc]}: Throughput", xs,
                   {"req/s": [s["rps"] for s in stages]}, "req/s", k6["unit"])
        line_chart(Path(str(base) + "_latency.svg"), f"{SHORT[sc]}: Latency (мс)", xs,
                   {"avg": [s["avg"] for s in stages], "p50": [s["p50"] for s in stages],
                    "p95": [s["p95"] for s in stages], "p99": [s["p99"] for s in stages]}, "мс", k6["unit"])
        line_chart(Path(str(base) + "_errors.svg"), f"{SHORT[sc]}: Error rate (%)", xs,
                   {"error %": [s["error_rate"] * 100 for s in stages]}, "%", k6["unit"])
        out += ["", f"![{SHORT[sc]} throughput]({img}chart_{sc}_throughput.svg)",
                f"![{SHORT[sc]} latency]({img}chart_{sc}_latency.svg)",
                f"![{SHORT[sc]} errors]({img}chart_{sc}_errors.svg)", ""]
        sat = a["sat"]
        if a["reached"]:
            out.append(f"**Saturation Point:** {sat['level']} {k6['unit']} (Throughput ≈ {sat['rps']:.0f} req/s, "
                       f"≥95% від піку {a['peak']:.0f} req/s). Далі додаткові VUs лише збільшують затримку: "
                       f"p95 {sat['p95']:.0f} → {stages[-1]['p95']:.0f} мс на {stages[-1]['level']} {k6['unit']}.")
        else:
            out.append(f"**Saturation Point не досягнуто:** Throughput росте до останнього рівня "
                       f"({stages[-1]['level']} {k6['unit']}). Додайте вищі рівні: `--levels ...,400`.")
        if a["err_i"] is not None:
            out.append(f"Помилки ≥1% починаються з рівня {stages[a['err_i']]['level']} {k6['unit']}.")
        extras = stages[a["sat_i"]]["extra"]
        if "no_courier" in extras:
            nc = sum(s["extra"].get("no_courier", 0) for s in stages)
            done = sum(s["extra"].get("workflows_completed", 0) for s in stages)
            out.append(f"Бізнес-відповіді 409 «немає вільних кур'єрів»: {nc}; завершених циклів: {done}.")
        res_stage = res.get("stages", {}).get(sat["stage"], {})
        verdict, evidence = bottleneck(res_stage, env, 3)
        out += ["", f"**Первинне вузьке місце (кандидат):** {verdict}.", ""]
        out += [f"- {e}" for e in evidence] + [""]
        cards.append({"sc": sc, "k6": k6, "a": a, "verdict": verdict, "stages": stages, "res": res})

    if cards:
        out += ["**Чому p99 значно більше за p50 і росте нелінійно.** Середнє приховує хвіст розподілу. Повільні запити "
                "потрапляють у p95/p99 через черги (час очікування вільного підключення в пулі, черга в event loop, "
                "блокування рядків у БД, промахи кешу, що вирушають у БД, паузи GC/планувальника та CPU throttling "
                "контейнера). Під навантаженням черга росте нелінійно (чим ближче завантаження ресурсу до 100%, "
                "тим різкіше зростає час очікування), тому хвіст деградує раніше й різкіше за медіану.", ""]

    # --- scale
    scale = [(n, sc, runs.get((sc, f"scale-{n}"))) for sc in TITLES for n in (1, 2, 3)]
    scale = [t for t in scale if t[2]]
    if scale:
        out += ["### 3. Scaling Impact Analysis (1 vs 2 vs 3 екземпляри)", "",
                "Тотожні умови: однаковий профіль навантаження, кеш увімкнено, ліміт CPU на екземпляр однаковий. "
                "**Scalability Efficiency Factor** E(N) = (RPS(N) / RPS(1)) / N: 1.00 означає лінійне масштабування.", "",
                "| Сценарій | Екземплярів | req/s | Speedup | E(N) | p50, мс | p95, мс | p99, мс | Error, % | CPU app, % квоти | CPU БД, % | Підключень до БД |",
                "|---|---|---|---|---|---|---|---|---|---|---|---|"]
        chart_series: dict[str, list[float]] = {}
        for sc in TITLES:
            base_rps = None
            for n in (1, 2, 3):
                run = runs.get((sc, f"scale-{n}"))
                if not run:
                    continue
                s = run["k6"]["stages"][0]
                base_rps = base_rps or s["rps"]
                speed = s["rps"] / base_rps if base_rps else 0
                rs = next(iter(run["res"].get("stages", {}).values()), {})
                cpu = rs.get("cpu_avg", {})
                apps = [v for k, v in cpu.items() if k.startswith("app")]
                app_util = (sum(apps) / len(apps)) / ((env.get("app_cpus_per_instance") or 0.5) * 100) * 100 if apps else None
                out.append(f"| {SHORT[sc]} | {n} | {s['rps']:.1f} | x{speed:.2f} | {speed / n:.2f} | {s['p50']:.1f} | "
                           f"{s['p95']:.1f} | {s['p99']:.1f} | {s['error_rate'] * 100:.2f} | {fmt(app_util, 0)} | "
                           f"{fmt(cpu.get('db'), 0)} | {rs.get('db_conns_max', 'n/a')} |")
                chart_series.setdefault(f"сценарій {SHORT[sc]}", []).append(s["rps"])
        line_chart(RESULTS / "chart_scale_rps.svg", "Scale-out: Throughput", ["1", "2", "3"], chart_series, "req/s",
                   "кількість екземплярів")
        out += ["", f"![scale]({img}chart_scale_rps.svg)", "",
                "Якщо E(N) помітно нижче 1.00, обчислювальний шар перестав бути обмеженням: подивіться на колонки "
                "CPU БД та кількість підключень (спільне сховище, блокування, пул).", ""]

    # --- cache
    cache = {lab: runs.get(("scenario_a_read", f"cache-{lab}")) for lab in ("disabled", "cold", "warm")}
    if any(cache.values()):
        out += ["### 4. Caching Impact Analysis (Scenario A)", "",
                "| Режим | req/s | Avg, мс | p50, мс | p95, мс | p99, мс | Cache hit ratio | Транзакцій БД/с | Транзакцій БД на запит | CPU БД, % |",
                "|---|---|---|---|---|---|---|---|---|---|"]
        names = {"disabled": "Cache Disabled", "cold": "Cold Cache (після FLUSH)", "warm": "Warm Cache (після розігріву)"}
        per_req: dict[str, float | None] = {}
        for lab, run in cache.items():
            if not run:
                continue
            s = run["k6"]["stages"][0]
            rs = next(iter(run["res"].get("stages", {}).values()), {})
            ex = s["extra"]
            total = ex.get("cache_hit", 0) + ex.get("cache_miss", 0) + ex.get("cache_bypass", 0)
            hit = f"{ex.get('cache_hit', 0) / total * 100:.0f}%" if total else "n/a"
            tx = rs.get("db_tx_per_s")
            per_req[lab] = tx / s["rps"] if tx and s["rps"] else None
            out.append(f"| {names[lab]} | {s['rps']:.1f} | {s['avg']:.1f} | {s['p50']:.1f} | {s['p95']:.1f} | "
                       f"{s['p99']:.1f} | {hit} | {fmt(tx)} | {fmt(per_req[lab], 2)} | "
                       f"{fmt(rs.get('cpu_avg', {}).get('db'), 0)} |")
        out.append("")
        if per_req.get("disabled") and per_req.get("warm"):
            red = (1 - per_req["warm"] / per_req["disabled"]) * 100
            out.append(f"Зниження навантаження на СУБД (транзакцій на запит): **{red:.0f}%** (Warm Cache проти Disabled).")
        d, w = cache["disabled"], cache["warm"]
        if d and w:
            sd, sw = d["k6"]["stages"][0], w["k6"]["stages"][0]
            out.append(f"Затримка p50: {sd['p50']:.1f} → {sw['p50']:.1f} мс, p95: {sd['p95']:.1f} → {sw['p95']:.1f} мс, "
                       f"p99: {sd['p99']:.1f} → {sw['p99']:.1f} мс; throughput: {sd['rps']:.0f} → {sw['rps']:.0f} req/s.")
        out.append("")

    # --- open model
    op = runs.get(("scenario_a_read", "open-model"))
    if op:
        out += ["### 5. Відкрита модель навантаження (фіксований RPS) і Coordinated Omission", "",
                "| Цільовий RPS | Досягнуто, req/s | Dropped iterations | p50, мс | p95, мс | p99, мс | Error, % |",
                "|---|---|---|---|---|---|---|"]
        for s in op["k6"]["stages"]:
            out.append(f"| {s['level']} | {s['rps']:.1f} | {s['extra'].get('dropped_iterations', 0)} | {s['p50']:.1f} | "
                       f"{s['p95']:.1f} | {s['p99']:.1f} | {s['error_rate'] * 100:.2f} |")
        out += ["", "У закритій моделі (VUs) клієнт чекає на відповідь, перш ніж надіслати наступний запит, тому "
                "при уповільненні системи генерується менше запитів, а повільні моменти потрапляють у вибірку рідше: "
                "хвостові перцентилі виглядають кращими, ніж їх бачили б реальні користувачі (**Coordinated Omission**). "
                "Відкрита модель тримає заданий темп незалежно від відповідей, тому надлишок видно як dropped_iterations "
                "і ріст затримок. Для чесного порівняння дивіться обидві моделі.", ""]

    # --- baseline card
    if cards:
        def stable_line(c):
            st = c["a"]["stable"]
            return (f"{SHORT[c['sc']]}: {st['rps']:.0f} req/s @ {st['level']} {c['k6']['unit']}" if st
                    else f"{SHORT[c['sc']]}: немає рівня в межах SLO")

        def at_stable(c, key):
            st = c["a"]["stable"]
            return f"{SHORT[c['sc']]}: {st[key]:.0f} мс" if st else f"{SHORT[c['sc']]}: n/a"

        common = min(len(c["stages"]) for c in cards)
        crit = max(cards, key=lambda c: c["stages"][common - 1]["p95"])
        sat_lines = []
        for c in cards:
            a = c["a"]
            sat_lines.append(f"{SHORT[c['sc']]}: {a['sat']['level']} {c['k6']['unit']}" +
                             ("" if a["reached"] else " (не досягнуто в межах тесту)"))
        out += ["### 6. System Performance Baseline", "", "```",
                "=== SYSTEM PERFORMANCE BASELINE ===",
                f"Environment Config: {env.get('app_cpus_per_instance', '?')} CPU/instance, 3 instances, "
                f"DB pool {env.get('db_pool_per_instance', '?')}/instance, Redis cache ON, "
                f"host {env.get('host_cpus', '?')} CPU / {env.get('host_mem_gib', '?')} GiB",
                f"Stable Throughput:  {' | '.join(stable_line(c) for c in cards)}   (SLO: p95 <= {slo_p95:.0f} мс, errors <= {slo_err:.1f}%)",
                f"Saturation Point:   {' | '.join(sat_lines)}",
                f"p95 / p99 Latency:  {' | '.join(at_stable(c, 'p95') + ' / ' + at_stable(c, 'p99').split(': ')[1] for c in cards)}  (під стабільним навантаженням)",
                f"Error Rate:         {' | '.join(SHORT[c['sc']] + ': ' + format(c['a']['sat']['error_rate'] * 100, '.2f') + '%' for c in cards)}  (на точці насичення)",
                f"Critical Scenario:  {TITLES[crit['sc']].split(' (')[0]} (найвищий p95 на {crit['stages'][common - 1]['level']} {crit['k6']['unit']}: "
                f"{crit['stages'][common - 1]['p95']:.0f} мс)",
                f"Primary Bottleneck: {crit['verdict']}",
                "```", ""]
    out += ["_Звіт згенеровано `python load-tests/report.py`. Числа відображають конкретне обладнання та момент прогону; "
            "відтворюваність забезпечують скрипти й фіксований SEED._", ""]
    return "\n".join(out)


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--slo-p95", type=float, default=500.0, help="прийнятна p95-затримка, мс (для Stable Throughput)")
    ap.add_argument("--slo-err", type=float, default=1.0, help="прийнятний відсоток помилок")
    ap.add_argument("--update-readme", action="store_true")
    args = ap.parse_args(argv)
    if not list(RESULTS.glob("*__*.json")):
        raise SystemExit("Немає результатів у load-tests/results/. Спершу: python load-tests/run_suite.py baseline")
    (RESULTS / "REPORT.md").write_text(build(args.slo_p95, args.slo_err, ""), encoding="utf-8")
    print(f"Записано {RESULTS / 'REPORT.md'} і графіки chart_*.svg")
    if args.update_readme:
        text = README.read_text(encoding="utf-8")
        start, end = "<!-- LAB5:report -->", "<!-- /LAB5:report -->"
        if start not in text or end not in text:
            raise SystemExit("У README.md немає маркерів <!-- LAB5:report --> ... <!-- /LAB5:report -->")
        body = build(args.slo_p95, args.slo_err, "load-tests/results/")
        # Заголовок розділу в README уже є, тому прибираємо перший рядок звіту.
        body = body.split("\n", 2)[2] if body.startswith("## ") else body
        before, rest = text.split(start, 1)
        _, after = rest.split(end, 1)
        README.write_text(before + start + "\n" + body + "\n" + end + after, encoding="utf-8")
        print("README.md оновлено")


if __name__ == "__main__":
    main()
