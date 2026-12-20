"""Generate a realistic Postgres log with an N+1 pattern: python demo/gen_nplus1_log.py > demo/nplus1_sample.log"""
import datetime as dt
t0 = dt.datetime(2026, 12, 18, 10, 0, 0)
n = 0
def line(pid, ms, sql, dur=0.3):
    global n
    n += 1
    ts = (t0 + dt.timedelta(milliseconds=ms)).strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    print(f"{ts} UTC [{pid}] LOG:  duration: {dur} ms  statement: {sql}")
ms = 0
for req, pid in enumerate((4101, 4102)):
    line(pid, ms, "SELECT id, total FROM orders WHERE customer_id = 1234 ORDER BY created_at DESC LIMIT 25", 18.2); ms += 20
    for oid in range(1000 + req * 100, 1025 + req * 100):
        line(pid, ms, f"SELECT * FROM order_items WHERE order_id = {oid}", 41.0); ms += 42
    ms += 3000
line(4103, ms, "SELECT * FROM customers WHERE id = 7"); 
