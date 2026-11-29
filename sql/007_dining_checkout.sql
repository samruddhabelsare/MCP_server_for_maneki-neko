BEGIN;

ALTER TABLE public.order_drafts ADD COLUMN IF NOT EXISTS revision bigint NOT NULL DEFAULT 0;

-- Keep the most recently edited open draft if an older install created duplicates.
WITH ranked AS (
    SELECT id, row_number() OVER (
        PARTITION BY session_id ORDER BY updated_at DESC, created_at DESC, id DESC
    ) AS position
    FROM public.order_drafts WHERE status = 'open'
)
UPDATE public.order_drafts d SET status = 'cancelled'
FROM ranked WHERE d.id = ranked.id AND ranked.position > 1;

CREATE UNIQUE INDEX IF NOT EXISTS order_drafts_one_open
    ON public.order_drafts (session_id) WHERE status = 'open';

CREATE OR REPLACE FUNCTION public.advance_draft_revision()
RETURNS trigger LANGUAGE plpgsql SET search_path = '' AS $$
BEGIN
    IF NEW.items IS DISTINCT FROM OLD.items THEN
        NEW.revision := OLD.revision + 1;
    END IF;
    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS advance_draft_revision ON public.order_drafts;
CREATE TRIGGER advance_draft_revision BEFORE UPDATE ON public.order_drafts
    FOR EACH ROW EXECUTE FUNCTION public.advance_draft_revision();

CREATE OR REPLACE FUNCTION public.dining_draft(
    p_session_id uuid, p_op text, p_name text DEFAULT '', p_qty integer DEFAULT 1,
    p_price numeric DEFAULT 0, p_instructions text DEFAULT NULL,
    p_draft_id uuid DEFAULT NULL, p_revision bigint DEFAULT NULL
)
RETURNS SETOF public.order_drafts LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_session public.sessions%ROWTYPE;
    v_draft public.order_drafts%ROWTYPE;
    v_items jsonb := '[]';
    v_line jsonb;
    v_match boolean := false;
BEGIN
    -- Draft writes and confirmation take locks in the same order.
    SELECT * INTO v_session FROM public.sessions WHERE id = p_session_id FOR UPDATE;
    IF NOT FOUND OR v_session.expires_at <= now() THEN
        RAISE EXCEPTION 'session_expired';
    END IF;

    SELECT * INTO v_draft FROM public.order_drafts
        WHERE session_id = p_session_id AND status = 'open' FOR UPDATE;
    IF p_draft_id IS NOT NULL AND (v_draft.id IS DISTINCT FROM p_draft_id OR
        (p_revision IS NOT NULL AND v_draft.revision <> p_revision)) THEN
        RAISE EXCEPTION 'draft_changed';
    END IF;
    IF v_draft.id IS NULL THEN
        INSERT INTO public.order_drafts (session_id, restaurant_id, items)
            VALUES (p_session_id, v_session.restaurant_id, '[]') RETURNING * INTO v_draft;
    END IF;

    IF p_op IN ('add', 'set', 'remove') THEN
        FOR v_line IN SELECT value FROM jsonb_array_elements(v_draft.items) LOOP
            IF lower(v_line->>'name') = lower(p_name) THEN
                v_match := true;
                IF p_op = 'remove' OR (p_op = 'set' AND p_qty = 0) THEN CONTINUE; END IF;
                v_line := v_line || jsonb_build_object(
                    'qty', CASE WHEN p_op = 'add' THEN (v_line->>'qty')::integer + p_qty ELSE p_qty END,
                    'price', p_price,
                    'instructions', coalesce(p_instructions, v_line->>'instructions', '')
                );
            END IF;
            v_items := v_items || jsonb_build_array(v_line);
        END LOOP;
        IF NOT v_match AND p_op IN ('add', 'set') AND p_qty > 0 THEN
            v_items := v_items || jsonb_build_array(jsonb_build_object(
                'name', p_name, 'qty', p_qty, 'price', p_price, 'instructions', coalesce(p_instructions, '')
            ));
        END IF;
    ELSIF p_op NOT IN ('get', 'clear') THEN
        RAISE EXCEPTION 'unknown_op';
    END IF;
    IF p_op <> 'get' AND v_items IS DISTINCT FROM v_draft.items THEN
        UPDATE public.order_drafts SET items = v_items WHERE id = v_draft.id RETURNING * INTO v_draft;
    END IF;
    RETURN NEXT v_draft;
END;
$$;

CREATE OR REPLACE FUNCTION public.confirm_dining_draft(
    p_session_id uuid, p_draft_id uuid, p_revision bigint
)
RETURNS jsonb LANGUAGE plpgsql SET search_path = '' AS $$
DECLARE
    v_session public.sessions%ROWTYPE;
    v_draft public.order_drafts%ROWTYPE;
    v_menu public.menu_items%ROWTYPE;
    v_order public.orders%ROWTYPE;
    v_line jsonb;
    v_items jsonb := '[]';
    v_total numeric := 0;
    v_changed boolean := false;
BEGIN
    SELECT * INTO v_session FROM public.sessions WHERE id = p_session_id FOR UPDATE;
    IF NOT FOUND OR v_session.expires_at <= now() THEN
        RETURN jsonb_build_object('error', 'session_expired');
    END IF;

    SELECT * INTO v_draft FROM public.order_drafts
        WHERE session_id = p_session_id AND id = p_draft_id FOR UPDATE;
    IF NOT FOUND OR v_draft.status = 'cancelled' THEN
        RETURN jsonb_build_object('error', 'draft_not_found');
    END IF;
    IF v_draft.status = 'confirmed' THEN
        SELECT * INTO v_order FROM public.orders WHERE id = v_draft.order_id;
        IF NOT FOUND THEN RETURN jsonb_build_object('error', 'order_not_found'); END IF;
        RETURN jsonb_build_object('order', to_jsonb(v_order));
    END IF;
    IF v_draft.revision <> p_revision THEN
        RETURN jsonb_build_object('error', 'draft_changed');
    END IF;
    IF jsonb_array_length(v_draft.items) = 0 THEN
        RETURN jsonb_build_object('error', 'empty_draft');
    END IF;

    FOR v_line IN SELECT value FROM jsonb_array_elements(v_draft.items) LOOP
        SELECT * INTO v_menu FROM public.menu_items
            WHERE restaurant_id = v_session.restaurant_id
              AND lower(trim(name)) = lower(trim(v_line->>'name'))
            ORDER BY id LIMIT 1 FOR SHARE;
        IF NOT FOUND OR NOT coalesce(v_menu.is_available, false) THEN
            RETURN jsonb_build_object('error', 'item_unavailable', 'item', v_line->>'name');
        END IF;
        v_changed := v_changed OR (v_line->>'price')::numeric <> v_menu.price;
        v_total := v_total + v_menu.price * (v_line->>'qty')::integer;
        v_items := v_items || jsonb_build_array(v_line || jsonb_build_object('price', v_menu.price));
    END LOOP;
    IF v_changed THEN
        UPDATE public.order_drafts SET items = v_items WHERE id = v_draft.id;
        RETURN jsonb_build_object('error', 'draft_changed');
    END IF;

    INSERT INTO public.orders (restaurant_id, customer_id, table_number, items, total_amount,
        status, customer_phone, bot_id)
    VALUES (v_session.restaurant_id, v_session.customer_id, v_session.table_number,
        v_items, v_total, 'pending', (SELECT phone FROM public.customers WHERE id = v_session.customer_id),
        (SELECT id FROM public.bots WHERE restaurant_id = v_session.restaurant_id
            AND table_number = v_session.table_number ORDER BY id LIMIT 1))
    RETURNING * INTO v_order;

    UPDATE public.order_drafts SET status = 'confirmed', order_id = v_order.id WHERE id = v_draft.id;
    RETURN jsonb_build_object('order', to_jsonb(v_order));
END;
$$;

REVOKE EXECUTE ON FUNCTION public.confirm_draft(uuid, jsonb, numeric) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.draft_apply(uuid, uuid, text, text, integer, numeric, text) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.dining_draft(uuid, text, text, integer, numeric, text, uuid, bigint) FROM PUBLIC, anon, authenticated;
REVOKE EXECUTE ON FUNCTION public.confirm_dining_draft(uuid, uuid, bigint) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.draft_apply(uuid, uuid, text, text, integer, numeric, text) TO service_role;
GRANT EXECUTE ON FUNCTION public.dining_draft(uuid, text, text, integer, numeric, text, uuid, bigint) TO service_role;
GRANT EXECUTE ON FUNCTION public.confirm_dining_draft(uuid, uuid, bigint) TO service_role;

COMMIT;
