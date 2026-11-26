-- 006_customer_history_index.sql
-- Optional performance index for customer order history lookups.
-- Used by:
--   - get_order_history (AI waiter tool)
--   - GET /sessions/{id}/history (list_customer_history)
--   - get_customer_context (top favorites)
--
-- Query pattern:
--   SELECT * FROM orders
--   WHERE customer_id = :customer_id
--     AND restaurant_id = :restaurant_id
--   ORDER BY created_at DESC
--   LIMIT :limit;

CREATE INDEX IF NOT EXISTS idx_orders_customer_history
    ON orders (customer_id, restaurant_id, created_at DESC)
    WHERE customer_id IS NOT NULL;
