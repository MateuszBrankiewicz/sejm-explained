#!/usr/bin/env python3
"""Spike: sprawdza dostępność stenogramów i głosowań w API Sejmu oraz mierzy czasy odpowiedzi.

Tylko stdlib. Grzecznie: jedno zapytanie naraz, przerwa między zapytaniami.
"""

import json
import statistics
import sys
import time
import urllib.error
import urllib.request

BASE = "https://api.sejm.gov.pl/sejm"
PAUSE = 0.5
UA = "sejm-api-spike/0.1"
timings: list[tuple[str, float, int, int]] = []  # (url, sekundy, status, bajty)
interesting_headers: dict[str, set[str]] = {}


def get(path: str, accept: str = "application/json"):
    url = path if path.startswith("http") else BASE + path
    req = urllib.request.Request(url, headers={"Accept": accept, "User-Agent": UA})
    t0 = time.perf_counter()
    status, body, headers = 0, b"", {}
    try:
        with urllib.request.urlopen(req, timeout=60) as r:
            status, body, headers = r.status, r.read(), dict(r.headers)
    except urllib.error.HTTPError as e:
        status, body, headers = e.code, e.read(), dict(e.headers)
    except Exception as e:  # timeout itp.
        print(f"  !! {url}: {e}")
    dt = time.perf_counter() - t0
    timings.append((url, dt, status, len(body)))
    for k, v in headers.items():
        kl = k.lower()
        if any(
            s in kl for s in ("rate", "limit", "retry", "cache", "etag", "last-modified", "server", "age")
        ):
            interesting_headers.setdefault(k, set()).add(v[:80])
    time.sleep(PAUSE)
    return status, body, headers


def jget(path: str):
    st, body, _ = get(path)
    if st != 200:
        return st, None
    try:
        return st, json.loads(body)
    except json.JSONDecodeError:
        return st, None


def check_term(term: int, detailed: bool):
    print(f"\n=== Kadencja {term} ===")
    st, procs = jget(f"/term{term}/proceedings")
    if not procs:
        print(f"  proceedings: HTTP {st}, brak danych")
        return
    procs = [p for p in procs if p.get("dates") and p.get("number", 0) > 0]
    procs.sort(key=lambda p: p["number"])
    print(
        f"  posiedzeń: {len(procs)} (nr {procs[0]['number']}–{procs[-1]['number']}, "
        f"{procs[0]['dates'][0]} … {procs[-1]['dates'][-1]})"
    )

    sample = [procs[0], procs[len(procs) // 2], procs[-1]] if detailed else [procs[0], procs[-1]]
    for p in sample:
        num, day = p["number"], p["dates"][0]
        st, tr = jget(f"/term{term}/proceedings/{num}/{day}/transcripts")
        stmts = (tr or {}).get("statements", []) if isinstance(tr, dict) else []
        line = f"  pos. {num} ({day}): transcripts HTTP {st}, wypowiedzi: {len(stmts)}"
        if stmts:
            # pierwsza wypowiedź merytoryczna (pomijamy 0 = otwarcie, jeśli jest)
            s = stmts[min(1, len(stmts) - 1)]
            st2, body, h = get(f"/term{term}/proceedings/{num}/{day}/transcripts/{s['num']}", "text/html")
            line += (
                f" | wypowiedź {s['num']} HTML: HTTP {st2}, {len(body)} B, typ {h.get('Content-Type', '?')}"
            )
            if detailed and st2 == 200 and p is sample[-1]:
                print("    pola wypowiedzi:", sorted(s.keys()))
                print("    fragment HTML:", body[:300].decode("utf-8", "replace").replace("\n", " "))
            st3, pdf, h3 = get(f"/term{term}/proceedings/{num}/{day}/transcripts/pdf", "application/pdf")
            line += f" | PDF: HTTP {st3}, {len(pdf) // 1024} KB"
        print(line)

        st, votes = jget(f"/term{term}/votings/{num}")
        nv = len(votes) if isinstance(votes, list) else 0
        line = f"    głosowania pos. {num}: HTTP {st}, {nv}"
        if nv:
            v = votes[0]
            st4, vd = jget(f"/term{term}/votings/{num}/{v['votingNumber']}")
            has_votes = bool(vd and vd.get("votes"))
            line += f" | szczegóły gł. {v['votingNumber']}: HTTP {st4}, imienne głosy: {has_votes}"
        print(line)


def check_pagination():
    print("\n=== Paginacja (kadencja 10) ===")
    for lim in (50, 500, 5000):
        st, data = jget(f"/term10/interpellations?limit={lim}")
        print(
            f"  interpellations limit={lim}: HTTP {st}, zwrócono {len(data) if isinstance(data, list) else '-'}"
        )
    st, data = jget("/term10/prints")
    print(f"  prints (bez limitu): HTTP {st}, zwrócono {len(data) if isinstance(data, list) else '-'}")


def check_rate(n: int = 10):
    """Krótka seria bez przerwy - tylko 10 lekkich zapytań, żeby zobaczyć, czy coś dławi."""
    print(f"\n=== Seria {n} zapytań bez przerwy ===")
    global PAUSE
    old, PAUSE = PAUSE, 0
    codes = [get("/term10/clubs")[0] for _ in range(n)]
    PAUSE = old
    print("  kody:", codes)


def main():
    st, terms = jget("/term")
    print("Kadencje w API:", [(t["num"], t.get("from"), t.get("to")) for t in terms or []])
    check_term(10, detailed=True)
    for t in (9, 8, 7, 6):
        check_term(t, detailed=False)
    check_pagination()
    check_rate()

    print("\n=== Czasy odpowiedzi ===")
    ds = [d for _, d, s, _ in timings if s == 200]
    print(
        f"  zapytań: {len(timings)}, OK: {len(ds)}, mediana {statistics.median(ds):.2f}s, max {max(ds):.2f}s"
    )
    for url, d, s, b in sorted(timings, key=lambda x: -x[1])[:5]:
        print(f"  {d:5.2f}s HTTP {s} {b // 1024:6d} KB  {url}")
    print("\n=== Ciekawe nagłówki ===")
    for k, v in interesting_headers.items():
        print(f"  {k}: {sorted(v)[:3]}")


if __name__ == "__main__":
    sys.exit(main())
