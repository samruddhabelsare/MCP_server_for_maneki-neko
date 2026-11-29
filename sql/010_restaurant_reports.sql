BEGIN;

CREATE INDEX IF NOT EXISTS orders_reporting_idx ON public.orders (restaurant_id, created_at);

CREATE OR REPLACE FUNCTION public.report_sales(
    p_restaurant_id uuid, p_start timestamptz, p_end timestamptz, p_timezone text
)
RETURNS jsonb LANGUAGE sql STABLE SET search_path = '' AS $$
WITH filtered AS (
    SELECT status, total_amount, created_at, items
    FROM public.orders WHERE restaurant_id = p_restaurant_id
      AND (p_start IS NULL OR created_at >= p_start)
      AND (p_end IS NULL OR created_at < p_end)
), item_totals AS (
    SELECT line->>'name' AS name,
           SUM(COALESCE((line->>'qty')::integer, 1)) AS sold,
           ROUND(SUM(COALESCE((line->>'qty')::integer, 1) * COALESCE((line->>'price')::numeric, 0)), 2) AS revenue
    FROM filtered
    CROSS JOIN LATERAL jsonb_array_elements(
        CASE WHEN jsonb_typeof(items) = 'array' THEN items ELSE '[]'::jsonb END
    ) AS menu(line)
    WHERE status IS DISTINCT FROM 'cancelled' AND line->>'name' IS NOT NULL
    GROUP BY line->>'name' ORDER BY sold DESC, name LIMIT 10
), days AS (
    SELECT (created_at AT TIME ZONE p_timezone)::date AS date, count(*) AS orders,
           ROUND(COALESCE(SUM(total_amount) FILTER (WHERE status = 'billed'), 0), 2) AS revenue
    FROM filtered WHERE created_at IS NOT NULL GROUP BY 1
), states AS (
    SELECT COALESCE(status, 'unknown') AS status, count(*) AS orders FROM filtered GROUP BY 1
)
SELECT jsonb_build_object(
    'total_orders', count(*),
    'total_revenue', ROUND(COALESCE(SUM(total_amount) FILTER (WHERE status = 'billed'), 0), 2),
    'average_order_value', ROUND(COALESCE(AVG(COALESCE(total_amount, 0)) FILTER (WHERE status = 'billed'), 0), 2),
    'top_items', COALESCE((SELECT jsonb_agg(
        jsonb_build_object('name', name, 'sold', sold, 'quantity', sold, 'revenue', revenue)
        ORDER BY sold DESC, name) FROM item_totals), '[]'::jsonb),
    'timeline', COALESCE((SELECT jsonb_agg(to_jsonb(days) ORDER BY date) FROM days), '[]'::jsonb),
    'orders_by_status', COALESCE((SELECT jsonb_object_agg(status, orders) FROM states), '{}'::jsonb)
)
FROM filtered;
$$;

CREATE OR REPLACE FUNCTION public.report_feedback(p_restaurant_id uuid, p_start timestamptz, p_end timestamptz)
RETURNS jsonb LANGUAGE sql STABLE SET search_path = '' AS $$
WITH filtered AS (
    SELECT f.order_id, f.rating, f.comment, f.created_at
    FROM public.feedback f JOIN public.orders o ON o.id = f.order_id
    WHERE o.restaurant_id = p_restaurant_id
      AND (p_start IS NULL OR f.created_at >= p_start)
      AND (p_end IS NULL OR f.created_at < p_end)
), counts AS (
    SELECT stars, count(filtered.rating) AS reviews
    FROM generate_series(1, 5) AS rating(stars)
    LEFT JOIN filtered ON filtered.rating = stars GROUP BY stars
), comments AS (
    SELECT order_id, rating, comment, created_at FROM filtered
    WHERE comment IS NOT NULL AND comment <> '' ORDER BY created_at DESC NULLS LAST, order_id LIMIT 10
)
SELECT jsonb_build_object(
    'total_feedback', count(*),
    'total_reviews', count(*),
    'average_rating', ROUND(AVG(rating), 2),
    'rating_breakdown', (SELECT jsonb_object_agg(stars, reviews) FROM counts),
    'distribution', (SELECT jsonb_object_agg(stars, reviews) FROM counts),
    'recent_comments', COALESCE((SELECT jsonb_agg(comment ORDER BY created_at DESC NULLS LAST, order_id) FROM comments), '[]'::jsonb),
    'detailed_comments', COALESCE((SELECT jsonb_agg(to_jsonb(comments) ORDER BY created_at DESC NULLS LAST, order_id) FROM comments), '[]'::jsonb)
)
FROM filtered;
$$;

REVOKE EXECUTE ON FUNCTION public.report_sales(uuid, timestamptz, timestamptz, text) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.report_feedback(uuid, timestamptz, timestamptz) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.report_sales(uuid, timestamptz, timestamptz, text) TO service_role;
GRANT EXECUTE ON FUNCTION public.report_feedback(uuid, timestamptz, timestamptz) TO service_role;

COMMIT;
