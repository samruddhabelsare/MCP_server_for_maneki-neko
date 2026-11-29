BEGIN;

-- Older seed schemas used a global phone constraint. A phone can have a profile at each restaurant.
ALTER TABLE public.customers DROP CONSTRAINT IF EXISTS customers_phone_key;

CREATE OR REPLACE FUNCTION public.identify_dining_session(
    p_session_id uuid, p_phone text, p_name text DEFAULT NULL, p_preferences text[] DEFAULT NULL
)
RETURNS SETOF public.customers LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_session public.sessions%ROWTYPE;
    v_customer public.customers%ROWTYPE;
BEGIN
    SELECT * INTO v_session FROM public.sessions WHERE id = p_session_id FOR UPDATE;
    IF NOT FOUND OR v_session.expires_at <= now() THEN RAISE EXCEPTION 'session_expired'; END IF;
    IF v_session.customer_id IS NOT NULL THEN
        SELECT * INTO v_customer FROM public.customers WHERE id = v_session.customer_id AND phone = p_phone;
        IF NOT FOUND THEN RAISE EXCEPTION 'customer_already_linked'; END IF;
        RETURN NEXT v_customer;
        RETURN;
    END IF;

    INSERT INTO public.customers AS c (restaurant_id, phone, name, visit_count, preferences)
    VALUES (v_session.restaurant_id, p_phone, COALESCE(p_name, 'Customer'), 1, COALESCE(p_preferences, '{}'))
    ON CONFLICT (restaurant_id, phone) DO UPDATE SET
        name = COALESCE(p_name, c.name),
        visit_count = COALESCE(c.visit_count, 0) + 1,
        preferences = ARRAY(SELECT DISTINCT value FROM unnest(
            COALESCE(c.preferences, '{}') || COALESCE(p_preferences, '{}')
        ) AS prefs(value) ORDER BY value)
    RETURNING * INTO v_customer;
    UPDATE public.sessions SET customer_id = v_customer.id WHERE id = p_session_id;
    RETURN NEXT v_customer;
END;
$$;

CREATE TABLE IF NOT EXISTS public.staff_requests (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    session_id uuid NOT NULL REFERENCES public.sessions(id) ON DELETE CASCADE,
    restaurant_id uuid NOT NULL REFERENCES public.restaurants(id) ON DELETE CASCADE,
    table_number integer NOT NULL,
    kind text NOT NULL CHECK (kind IN ('staff', 'bill')),
    status text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'acknowledged', 'resolved')),
    payment_method text CHECK (payment_method IN ('upi', 'card', 'cash')),
    created_at timestamptz NOT NULL DEFAULT now()
);

ALTER TABLE public.staff_requests ENABLE ROW LEVEL SECURITY;
CREATE UNIQUE INDEX IF NOT EXISTS staff_requests_one_open
    ON public.staff_requests (session_id, kind) WHERE status <> 'resolved';
CREATE INDEX IF NOT EXISTS staff_requests_queue
    ON public.staff_requests (restaurant_id, created_at) WHERE status <> 'resolved';

CREATE OR REPLACE FUNCTION public.request_table_service(
    p_session_id uuid, p_kind text, p_payment_method text DEFAULT NULL
)
RETURNS SETOF public.staff_requests LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_session public.sessions%ROWTYPE;
    v_request public.staff_requests%ROWTYPE;
BEGIN
    SELECT * INTO v_session FROM public.sessions WHERE id = p_session_id FOR UPDATE;
    IF NOT FOUND OR v_session.expires_at <= now() THEN RAISE EXCEPTION 'session_expired'; END IF;

    SELECT * INTO v_request FROM public.staff_requests WHERE session_id = p_session_id
        AND kind = p_kind AND status <> 'resolved';
    IF FOUND THEN RETURN NEXT v_request; RETURN; END IF;

    IF p_kind = 'bill' AND NOT EXISTS (
        SELECT 1 FROM public.order_drafts d JOIN public.orders o ON o.id = d.order_id
        WHERE d.session_id = p_session_id AND d.status = 'confirmed'
          AND o.status NOT IN ('billed', 'cancelled')
    ) THEN RAISE EXCEPTION 'no_open_bill'; END IF;

    INSERT INTO public.staff_requests (session_id, restaurant_id, table_number, kind, payment_method)
    VALUES (p_session_id, v_session.restaurant_id, v_session.table_number, p_kind, p_payment_method)
    RETURNING * INTO v_request;
    RETURN NEXT v_request;
END;
$$;

CREATE OR REPLACE FUNCTION public.settle_table_bill(p_restaurant_id uuid, p_request_id uuid, p_payment_method text)
RETURNS SETOF public.staff_requests LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_request public.staff_requests%ROWTYPE;
BEGIN
    SELECT * INTO v_request FROM public.staff_requests WHERE id = p_request_id
        AND restaurant_id = p_restaurant_id AND kind = 'bill';
    IF NOT FOUND THEN RETURN; END IF;

    PERFORM id FROM public.sessions WHERE id = v_request.session_id FOR UPDATE;
    SELECT * INTO v_request FROM public.staff_requests WHERE id = p_request_id FOR UPDATE;
    IF v_request.status = 'resolved' THEN RETURN NEXT v_request; RETURN; END IF;

    -- Lock order rows before checking delivery, so settlement and status edits cannot race.
    PERFORM o.id FROM public.order_drafts d JOIN public.orders o ON o.id = d.order_id
        WHERE d.session_id = v_request.session_id AND d.status = 'confirmed' FOR UPDATE OF o;
    IF EXISTS (
        SELECT 1 FROM public.order_drafts d JOIN public.orders o ON o.id = d.order_id
        WHERE d.session_id = v_request.session_id AND d.status = 'confirmed'
          AND o.status NOT IN ('delivered', 'billed', 'cancelled')
    ) THEN RAISE EXCEPTION 'delivery_pending'; END IF;

    UPDATE public.orders o SET status = 'billed', payment_method = p_payment_method
        FROM public.order_drafts d WHERE d.order_id = o.id AND d.session_id = v_request.session_id
          AND d.status = 'confirmed' AND o.status = 'delivered';
    UPDATE public.staff_requests SET status = 'resolved', payment_method = p_payment_method
        WHERE id = p_request_id RETURNING * INTO v_request;
    RETURN NEXT v_request;
END;
$$;

REVOKE EXECUTE ON FUNCTION public.request_table_service(uuid, text, text) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.settle_table_bill(uuid, uuid, text) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.identify_dining_session(uuid, text, text, text[]) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.request_table_service(uuid, text, text) TO service_role;
GRANT EXECUTE ON FUNCTION public.settle_table_bill(uuid, uuid, text) TO service_role;
GRANT EXECUTE ON FUNCTION public.identify_dining_session(uuid, text, text, text[]) TO service_role;
GRANT SELECT, INSERT, UPDATE ON public.staff_requests TO service_role;

-- Private restaurant records are accessed through the authorized server routes.
REVOKE ALL ON public.restaurant_credentials, public.orders, public.customers, public.feedback,
    public.bots, public.conversation_logs, public.staff_requests FROM PUBLIC, anon, authenticated;
REVOKE INSERT, UPDATE, DELETE ON public.menu_items, public.restaurants, public.restaurant_tables
    FROM PUBLIC, anon, authenticated;

COMMIT;
