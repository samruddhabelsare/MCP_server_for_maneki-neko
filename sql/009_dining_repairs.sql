BEGIN;

ALTER TABLE public.sessions ADD COLUMN IF NOT EXISTS seated_at timestamptz;
GRANT SELECT, INSERT, UPDATE, DELETE ON public.sessions, public.order_drafts, public.conversations, public.messages TO service_role;

-- Guests with existing kitchen orders can finish the visit during the rollout.
UPDATE public.sessions s SET seated_at = now()
WHERE s.seated_at IS NULL AND s.expires_at > now()
  AND EXISTS (SELECT 1 FROM public.order_drafts d WHERE d.session_id = s.id AND d.status = 'confirmed');

CREATE UNIQUE INDEX IF NOT EXISTS feedback_one_per_order ON public.feedback (order_id);

DROP POLICY IF EXISTS "Public read credentials" ON public.restaurant_credentials;
DROP POLICY IF EXISTS "Dev portal insert credentials" ON public.restaurant_credentials;
DROP POLICY IF EXISTS "Dev portal delete credentials" ON public.restaurant_credentials;
DROP POLICY IF EXISTS "Dev portal insert restaurants" ON public.restaurants;
DROP POLICY IF EXISTS "Dev portal update restaurants" ON public.restaurants;
DROP POLICY IF EXISTS "Dev portal delete restaurants" ON public.restaurants;
DROP POLICY IF EXISTS "Dev portal insert tables" ON public.restaurant_tables;
DROP POLICY IF EXISTS "Dev portal update tables" ON public.restaurant_tables;
DROP POLICY IF EXISTS "Dev portal delete tables" ON public.restaurant_tables;

CREATE OR REPLACE FUNCTION public.settle_reviewed_bill(
    p_restaurant_id uuid, p_request_id uuid, p_payment_method text,
    p_order_ids uuid[], p_amount_due numeric
)
RETURNS SETOF public.staff_requests LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_request public.staff_requests%ROWTYPE;
    v_ids uuid[];
    v_amount numeric;
    v_waiting integer;
BEGIN
    SELECT * INTO v_request FROM public.staff_requests WHERE id = p_request_id
        AND restaurant_id = p_restaurant_id AND kind = 'bill';
    IF NOT FOUND THEN RETURN; END IF;

    PERFORM id FROM public.sessions WHERE id = v_request.session_id FOR UPDATE;
    SELECT * INTO v_request FROM public.staff_requests WHERE id = p_request_id FOR UPDATE;
    IF NOT FOUND THEN RETURN; END IF;
    IF v_request.status = 'resolved' THEN RETURN NEXT v_request; RETURN; END IF;

    PERFORM o.id FROM public.order_drafts d JOIN public.orders o ON o.id = d.order_id
        WHERE d.session_id = v_request.session_id AND d.status = 'confirmed'
          AND d.restaurant_id = p_restaurant_id AND o.restaurant_id = p_restaurant_id
        ORDER BY o.id FOR UPDATE OF o;
    SELECT COALESCE(array_agg(o.id ORDER BY o.id), '{}'::uuid[]),
           COALESCE(sum(o.total_amount), 0),
           count(*) FILTER (WHERE o.status <> 'delivered')
    INTO v_ids, v_amount, v_waiting
    FROM public.order_drafts d JOIN public.orders o ON o.id = d.order_id
    WHERE d.session_id = v_request.session_id AND d.status = 'confirmed'
      AND d.restaurant_id = p_restaurant_id AND o.restaurant_id = p_restaurant_id
      AND o.status IN ('pending', 'preparing', 'ready', 'delivered');

    IF v_ids IS DISTINCT FROM ARRAY(SELECT unnest(p_order_ids) ORDER BY 1)
       OR v_amount IS DISTINCT FROM p_amount_due
       OR (p_payment_method IS NULL) <> (cardinality(v_ids) = 0) THEN
        RAISE EXCEPTION 'bill_changed';
    END IF;
    IF v_waiting > 0 THEN RAISE EXCEPTION 'delivery_pending'; END IF;
    IF cardinality(v_ids) > 0 THEN
        UPDATE public.orders SET status = 'billed', payment_method = p_payment_method WHERE id = ANY(v_ids);
    END IF;
    UPDATE public.staff_requests SET status = 'resolved', payment_method = p_payment_method
        WHERE id = p_request_id RETURNING * INTO v_request;
    RETURN NEXT v_request;
END;
$$;

REVOKE EXECUTE ON FUNCTION public.settle_reviewed_bill(uuid, uuid, text, uuid[], numeric)
    FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.settle_reviewed_bill(uuid, uuid, text, uuid[], numeric) TO service_role;

COMMIT;
