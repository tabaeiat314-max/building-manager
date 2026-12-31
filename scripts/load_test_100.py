#!/usr/bin/env python3
"""100-concurrent-user load test on real PostgreSQL (pgserver throwaway).

10 buildings x 10 users (1 manager, 1 supervisor, 8 residents) = 100.
Each user logs in (password) then concurrently: dashboard/API me,
balance or report, plus writes (manager: charge+expense; resident:
receipt submit). Measures p50/p95/errors; verifies ledger balanced,
allocations sum to charges, cross-building leakage blocked.
Usage: .venv/bin/python -m scripts.load_test_100 [workers]
"""
import asyncio, os, statistics, subprocess, sys, tempfile, time, uuid
sys.path.insert(0, os.getcwd())
WORKERS = sys.argv[1] if len(sys.argv) > 1 else "2"
PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 200

def pct(xs, q):
    xs = sorted(xs); return xs[min(len(xs)-1, int(q*len(xs)))] if xs else 0

async def main():
    import pgserver
    srv = pgserver.get_server(tempfile.mkdtemp(prefix="bm-load-"))
    url = srv.get_uri().replace("postgresql://", "postgresql+asyncpg://", 1)
    env = dict(os.environ, DATABASE_URL=url, OTP_DEV_SIMULATION="true",
               OTP_RESEND_COOLDOWN_SECONDS="0", AUTH_RATE_LIMIT_PER_MINUTE="100000",
               AUTH_RATE_LIMIT_IP_PER_MINUTE="100000", PYTHONPATH=".")
    r = subprocess.run([sys.executable, "-m", "alembic", "upgrade", "head"],
                       capture_output=True, text=True, env=env, timeout=300)
    assert r.returncode == 0, r.stdout + r.stderr
    os.environ.update(env)
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from app.core.security import hash_password
    from app.models.core import (Building, Occupancy, Person, RoleAssignment,
                                 Unit, User, UserAuthMethod)
    engine = create_async_engine(url)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    users = []  # (phone, role, building_id, unit_id)
    pw_hash = hash_password("load-test-pass-1")
    async with Session() as db:
        for b_i in range(10):
            b = Building(name=f"ساختمان بار {b_i}",
                         manager_proof_status="VERIFIED")
            db.add(b); await db.flush()
            units = []
            for u_i in range(8):
                u = Unit(building_id=b.id, unit_number=str(u_i+1), area_sqm=80)
                db.add(u); units.append(u)
            await db.flush()
            roles = ["MANAGER", "SUPERVISOR"] + ["RESIDENT"]*8
            for i, role in enumerate(roles):
                phone = f"+98912{b_i:02d}{i:05d}"
                p = Person(full_name=f"کاربر {b_i}-{i}", phone=phone)
                db.add(p); await db.flush()
                user = User(person_id=p.id, is_active=True); db.add(user)
                await db.flush()
                db.add(UserAuthMethod(user_id=user.id, method="PASSWORD",
                                      secret_hash=pw_hash))
                db.add(RoleAssignment(building_id=b.id, person_id=p.id, role=role))
                unit = units[i-2] if role == "RESIDENT" else units[0]
                if role == "RESIDENT":
                    db.add(Occupancy(unit_id=unit.id, person_id=p.id,
                                     occupants_count=2))
                users.append((phone, role, str(b.id), str(unit.id)))
        await db.commit()
    await engine.dispose()

    port = 18765
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app.main:app", "--port", str(port),
         "--workers", WORKERS, "--log-level", "warning"],
        env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    import httpx
    base = f"http://127.0.0.1:{port}"
    try:
        async with httpx.AsyncClient(timeout=60, trust_env=False) as c:
            for _ in range(100):
                try:
                    if (await c.get(base + "/health")).status_code == 200: break
                except Exception: pass
                await asyncio.sleep(0.3)
            lat, errors = {}, []
            async def timed(name, coro):
                t0 = time.perf_counter()
                try:
                    r = await coro
                    lat.setdefault(name, []).append((time.perf_counter()-t0)*1000)
                    if r.status_code >= 400:
                        errors.append((name, r.status_code, r.text[:120]))
                    return r
                except Exception as e:
                    lat.setdefault(name, []).append((time.perf_counter()-t0)*1000)
                    errors.append((name, "EXC", str(e)[:120])); return None
            async def one(idx, phone, role, bid, unit):
                r = await timed("login", c.post(base+"/api/auth/password/login",
                    json={"phone": phone, "password": "load-test-pass-1"}))
                if r is None or r.status_code != 200: return
                h = {"Authorization": "Bearer " + r.json()["access_token"]}
                await timed("dashboard_me", c.get(base+"/api/me", headers=h))
                if role == "RESIDENT":
                    await timed("balance", c.get(f"{base}/api/units/{unit}/balance", headers=h))
                    await timed("receipt", c.post(
                        f"{base}/api/units/{unit}/payment-submissions", headers=h,
                        data={"amount_toman": 50000, "paid_at": "2026-12-21",
                              "tracking_code": f"LOAD-{idx}",
                              "idempotency_key": f"load-{idx}"},
                        files={"receipt": ("r.png", PNG+str(idx).encode(), "image/png")}))
                elif role == "MANAGER":
                    await timed("charge", c.post(f"{base}/api/buildings/{bid}/charges",
                        headers=h, json={"title": "شارژ بار",
                        "total_amount_toman": 800000,
                        "idempotency_key": f"load-charge-{idx}"}))
                    await timed("expense", c.post(f"{base}/api/buildings/{bid}/expenses",
                        headers=h, data={"title": "هزینه بار", "category": "عمومی",
                        "amount_toman": 100000, "payment_source": "UNPAID",
                        "idempotency_key": f"load-exp-{idx}"}))
                    await timed("report", c.get(
                        f"{base}/api/buildings/{bid}/reports/financial", headers=h))
                else:
                    await timed("report", c.get(
                        f"{base}/api/buildings/{bid}/reports/financial", headers=h))
                # leakage probe: other building report must be 403 for non-manager
                other = users[(idx+10) % 100][2]
                if other != bid and role != "MANAGER":
                    r2 = await c.get(f"{base}/api/buildings/{other}/reports/financial", headers=h)
                    if r2.status_code != 403:
                        errors.append(("leakage", r2.status_code, other))
            t0 = time.perf_counter()
            await asyncio.gather(*(one(i, *u) for i, u in enumerate(users)))
            wall = time.perf_counter() - t0
        total = sum(len(v) for v in lat.values())
        print(f"users=100 workers={WORKERS} requests={total} wall={wall:.1f}s "
              f"rps={total/wall:.1f} errors={len(errors)}")
        for name, xs in sorted(lat.items()):
            print(f"  {name}: n={len(xs)} p50={pct(xs,.5):.0f}ms "
                  f"p95={pct(xs,.95):.0f}ms max={max(xs):.0f}ms")
        for e in errors[:10]: print("  ERR", e)
    finally:
        proc.terminate()
        try: proc.wait(timeout=10)
        except Exception: proc.kill()
    # Integrity checks straight in DB
    from sqlalchemy import func, select
    from app.models.finance import (Charge, ChargeAllocation, FinancialLedger,
                                    LedgerEvent, PaymentSubmission)
    engine = create_async_engine(url)
    Session = async_sessionmaker(engine, expire_on_commit=False)
    async with Session() as db:
        debit = (await db.execute(select(func.coalesce(
            func.sum(FinancialLedger.debit_toman), 0)))).scalar_one()
        credit = (await db.execute(select(func.coalesce(
            func.sum(FinancialLedger.credit_toman), 0)))).scalar_one()
        charges = (await db.execute(select(Charge))).scalars().all()
        bad = 0
        for ch in charges:
            s = (await db.execute(select(func.coalesce(func.sum(
                ChargeAllocation.amount_toman), 0)).where(
                ChargeAllocation.charge_id == ch.id))).scalar_one()
            if s != ch.total_amount_toman: bad += 1
        subs = (await db.execute(select(func.count()).select_from(
            PaymentSubmission))).scalar_one()
        events = (await db.execute(select(func.count()).select_from(
            LedgerEvent))).scalar_one()
    print(f"ledger debit={debit} credit={credit} balanced={debit==credit} "
          f"charges={len(charges)} bad_allocations={bad} "
          f"submissions={subs} ledger_events={events}")
    assert debit == credit and bad == 0
    print("LOAD TEST DONE")

if __name__ == "__main__":
    asyncio.run(main())
