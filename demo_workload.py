"""Queries used by the Docker demo and the before/after benchmark (each has a different bottleneck)."""
from .hypopg_eval import WorkloadQuery

DEMO_QUERIES: list[WorkloadQuery] = [
    WorkloadQuery(name="recent-orders-for-customer", sql="""
SELECT id, total, created_at FROM orders
WHERE customer_id = 1234 AND status = 'shipped'
ORDER BY created_at DESC LIMIT 20"""),
    WorkloadQuery(name="pending-orders-last-2-days", sql="""
SELECT count(*), sum(total) FROM orders
WHERE status = 'pending' AND created_at >= now() - interval '2 days'"""),
    WorkloadQuery(name="customer-top-products-join", sql="""
SELECT oi.product_id, sum(oi.quantity) AS units
FROM orders o JOIN order_items oi ON oi.order_id = o.id
WHERE o.customer_id = 1234
GROUP BY oi.product_id ORDER BY units DESC LIMIT 10"""),
    WorkloadQuery(name="monthly-orders-sorted-by-total", sql="""
SELECT id, customer_id, total FROM orders
WHERE created_at >= now() - interval '30 days'
ORDER BY total DESC"""),
    WorkloadQuery(name="platinum-DE-customers-order-counts", sql="""
SELECT c.id, count(o.id) FROM customers c JOIN orders o ON o.customer_id = c.id
WHERE c.country = 'DE' AND c.tier = 'platinum' AND c.id < 3000
GROUP BY c.id"""),
]
