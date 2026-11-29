// Run with PGLITE_MODULE set to the path of an installed @electric-sql/pglite package.
// All schema changes and exercises run against an in-memory PostgreSQL database.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';

const require = createRequire(import.meta.url);
const { PGlite } = require(process.env.PGLITE_MODULE || '@electric-sql/pglite');
const db = new PGlite();
const restaurant = 'aaaaaaaa-0000-0000-0000-000000000001';
const session = 'bbbbbbbb-0000-0000-0000-000000000001';
const otherSession = 'bbbbbbbb-0000-0000-0000-000000000002';
const seededBot = 'cccccccc-0000-0000-0000-000000000001';

try {
    await db.exec(`
        CREATE ROLE anon;
        CREATE ROLE authenticated;
        CREATE ROLE service_role BYPASSRLS;
        CREATE TABLE restaurants (id uuid PRIMARY KEY);
        CREATE TABLE restaurant_credentials (id uuid PRIMARY KEY);
        CREATE TABLE restaurant_tables (id uuid PRIMARY KEY);
        CREATE TABLE bots (id uuid PRIMARY KEY, restaurant_id uuid, table_number int);
        CREATE TABLE customers (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), restaurant_id uuid, phone text UNIQUE,
            name text NOT NULL, visit_count int, preferences text[]
        );
        CREATE TABLE menu_items (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), restaurant_id uuid, name text,
            price numeric, is_available boolean
        );
        CREATE TABLE orders (
            id uuid PRIMARY KEY DEFAULT gen_random_uuid(), restaurant_id uuid, customer_id uuid,
            table_number int, items jsonb, total_amount numeric, status text, customer_phone text,
            payment_method text DEFAULT 'cash', created_at timestamptz DEFAULT now()
        );
        CREATE TABLE feedback (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), order_id uuid,
            rating int, comment text, created_at timestamptz DEFAULT now());
        CREATE TABLE conversation_logs (id uuid PRIMARY KEY);
        GRANT ALL ON ALL TABLES IN SCHEMA public TO anon;
        ALTER DEFAULT PRIVILEGES GRANT ALL ON TABLES TO service_role;
        GRANT ALL ON ALL TABLES IN SCHEMA public TO service_role;
    `);
    for (const migration of [
        '001_drafts_conversations', '002_confirm_draft_rpc', '003_schema_patches',
        '004_atomic_draft_ops', '005_kds_index', '006_customer_history_index',
        '007_dining_checkout', '008_staff_and_service',
        '009_dining_repairs', '010_restaurant_reports', '011_table_verification_requests',
    ]) {
        await db.exec(await readFile(new URL(`../sql/${migration}.sql`, import.meta.url), 'utf8'));
    }

    await db.query('INSERT INTO restaurants VALUES ($1)', [restaurant]);
    await db.query('INSERT INTO bots VALUES ($1, $2, 3)', [seededBot, restaurant]);
    await db.query(`INSERT INTO sessions(id, restaurant_id, table_number, expires_at)
        VALUES ($1, $3, 3, now() + interval '1 hour'), ($2, $3, 3, now() + interval '1 hour')`,
    [session, otherSession, restaurant]);
    await db.query(`INSERT INTO menu_items (restaurant_id, name, price, is_available)
        VALUES ($1, 'Ramen', 200, true)`, [restaurant]);

    await db.exec('SET ROLE service_role');
    const one = async (sql, args) => (await db.query(sql, args)).rows[0];
    const draft = async (op, { qty = 1, price = 200, notes = null, version = {} } = {}) =>
        one('SELECT * FROM dining_draft($1,$2,$3,$4,$5,$6,$7,$8)',
            [session, op, 'Ramen', qty, price, notes, version.id ?? null, version.revision ?? null]);
    const confirm = async (version, sessionId = session) =>
        (await one('SELECT confirm_dining_draft($1,$2,$3) AS result',
            [sessionId, version.id, version.revision])).result;

    const identity = await one("SELECT * FROM identify_dining_session($1, '+919999900000', 'Meera')", [session]);
    assert.equal(identity.visit_count, 1);
    assert.equal((await one("SELECT * FROM identify_dining_session($1, '+919999900000')", [session])).visit_count, 1);
    await assert.rejects(one("SELECT * FROM identify_dining_session($1, '+919999900001')", [session]),
        /customer_already_linked/);

    const initial = await draft('get');
    const withItem = await draft('add', { version: initial, notes: 'No onions' });
    assert.equal(withItem.items[0].qty, 1);
    assert.equal(withItem.items[0].instructions, 'No onions');
    assert.equal(withItem.revision, initial.revision + 1);
    const edited = await draft('set', { qty: 2, notes: '', version: withItem });
    assert.equal(edited.items[0].instructions, '');
    await assert.rejects(draft('set', { qty: 3, version: withItem }), /draft_changed/);
    assert.deepEqual(await confirm(edited, otherSession), { error: 'draft_not_found' });

    await db.exec('UPDATE menu_items SET is_available = false');
    assert.deepEqual(await confirm(edited), { error: 'item_unavailable', item: 'Ramen' });
    assert.equal((await one('SELECT count(*)::int AS n FROM orders')).n, 0);
    await db.exec('UPDATE menu_items SET is_available = true, price = 250');
    assert.deepEqual(await confirm(edited), { error: 'draft_changed' });
    const quoted = await draft('get');
    assert.equal(quoted.items[0].price, 250);
    assert.equal((await one('SELECT count(*)::int AS n FROM orders')).n, 0);

    // Duplicate in-flight calls and a later replay exercise the exact database confirmation function.
    const [first, duplicate] = await Promise.all([confirm(quoted), confirm(quoted)]);
    assert.equal(first.order.id, duplicate.order.id);
    assert.equal((await confirm(quoted)).order.id, first.order.id);
    assert.equal(first.order.total_amount, 500);
    assert.equal(first.order.bot_id, seededBot);
    assert.equal((await one('SELECT count(*)::int AS n FROM orders')).n, 1);
    await assert.rejects(draft('add', { version: quoted }), /draft_changed/);

    const secondDraft = await draft('add', { price: 250 });
    const second = await confirm(secondDraft);
    assert.notEqual(second.order.id, first.order.id);
    const bill = await one(`SELECT * FROM request_table_service($1, 'bill', 'card')`, [session]);
    const repeatedBill = await one(`SELECT * FROM request_table_service($1, 'bill', 'cash')`, [session]);
    assert.equal(repeatedBill.id, bill.id);
    const reviewed = (request, payment, ids, amount) => one(
        'SELECT * FROM settle_reviewed_bill($1,$2,$3,$4,$5)', [restaurant, request, payment, ids, amount]);
    await assert.rejects(reviewed(bill.id, 'card', [first.order.id, second.order.id], 750), /delivery_pending/);
    await db.exec("UPDATE orders SET status = 'delivered'");
    await assert.rejects(reviewed(bill.id, 'card', [first.order.id], 500), /bill_changed/);
    await assert.rejects(reviewed(bill.id, 'card', [first.order.id, second.order.id], 749), /bill_changed/);
    const settled = await reviewed(bill.id, 'card', [first.order.id, second.order.id], 750);
    assert.equal(settled.status, 'resolved');
    assert.equal((await one("SELECT count(*)::int AS n FROM orders WHERE status = 'billed' AND payment_method = 'card'")).n, 2);
    assert.equal((await reviewed(bill.id, 'card', [first.order.id, second.order.id], 750)).status, 'resolved');

    const cancelledRound = await confirm(await draft('add', { price: 250 }));
    const emptyRequest = await one("SELECT * FROM request_table_service($1, 'bill', 'cash')", [session]);
    await db.query("UPDATE orders SET status = 'cancelled' WHERE id = $1", [cancelledRound.order.id]);
    const closed = await reviewed(emptyRequest.id, null, [], 0);
    assert.equal(closed.status, 'resolved');
    assert.equal(closed.payment_method, null);

    await db.query('INSERT INTO feedback (order_id, rating, comment) VALUES ($1, 4, $2)', [first.order.id, 'Good']);
    await assert.rejects(one('INSERT INTO feedback (order_id, rating) VALUES ($1, 5)', [first.order.id]), /duplicate key/);
    const sales = (await one("SELECT report_sales($1, NULL, NULL, 'Asia/Kolkata') AS data", [restaurant])).data;
    assert.equal(sales.total_orders, 3);
    assert.equal(sales.total_revenue, 750);
    assert.equal(sales.timeline.reduce((total, day) => total + day.revenue, 0), 750);
    const reviews = (await one('SELECT report_feedback($1, NULL, NULL) AS data', [restaurant])).data;
    assert.equal(reviews.total_feedback, 1);
    assert.equal(reviews.average_rating, 4);
    assert.equal(reviews.rating_breakdown['4'], 1);

    await db.exec('RESET ROLE; SET ROLE anon');
    await assert.rejects(one('SELECT * FROM orders'), /permission denied/);
    await assert.rejects(confirm(quoted), /permission denied/);
    await assert.rejects(one('SELECT report_feedback($1, NULL, NULL)', [restaurant]), /permission denied/);
    console.log('PostgreSQL checkout and staff migration checks passed.');
} finally {
    await db.close();
}
