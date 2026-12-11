def build_query(observation):
    request = observation.get('request', {})
    parameters = request.get('parameters', {})
    rules = request.get('rules', {})
    tables = {t['name']: {c['name'] for c in t.get('columns', [])} for t in observation.get('schema', [])}
    def has(table, columns):
        return table in tables and all(c in tables[table] for c in columns)
    def literal(value):
        return "'" + value.replace("'", "''") + "'"
    kind = request.get('report_kind')
    if kind == 'net_customer_revenue':
        if set(parameters) != {'start', 'end'} or observation.get('output_columns') != ['customer_id', 'net_cents']:
            return None
        paid = rules.get('paid_state')
        refunded = rules.get('refund_state')
        timing = rules.get('refund_time')
        if not isinstance(paid, str) or not isinstance(refunded, str) or timing not in ['all_successful', 'before_report_end'] or rules.get('include_zero_customers') is not True:
            return None
        extra = ''
        if has('customers', ['customer_id']) and has('orders', ['order_id', 'customer_id', 'state', 'ordered_at', 'gross_cents']) and has('refunds', ['order_id', 'state', 'created_at', 'cents']):
            customers, customer, orders, order, state, stamp = 'customers', 'customer_id', 'orders', 'order_id', 'state', 'ordered_at'
            refunds, refund_state, refund_stamp, amount, gross = 'refunds', 'state', 'created_at', 'cents', 'o.gross_cents'
        elif has('accounts', ['account_key']) and has('sales', ['order_key', 'account_key', 'payment_state', 'placed_at']) and has('sale_totals', ['order_key', 'cents']) and has('reimbursements', ['order_key', 'refund_state', 'recorded_at', 'cents']):
            customers, customer, orders, order, state, stamp = 'accounts', 'account_key', 'sales', 'order_key', 'payment_state', 'placed_at'
            refunds, refund_state, refund_stamp, amount, gross = 'reimbursements', 'refund_state', 'recorded_at', 'cents', 'g.cents'
            extra = ' JOIN sale_totals AS g ON g.order_key = o.order_key'
        elif has('clients', ['client_key']) and has('invoices', ['invoice_key', 'client_key', 'payment_state', 'placed_at', 'gross_major']) and has('credit_notes', ['invoice_key', 'state', 'recorded_at', 'amount_major']):
            if 'exactly two decimal' not in observation.get('documentation', ''):
                return None
            customers, customer, orders, order, state, stamp = 'clients', 'client_key', 'invoices', 'invoice_key', 'payment_state', 'placed_at'
            refunds, refund_state, refund_stamp = 'credit_notes', 'state', 'recorded_at'
            amount = "CAST(REPLACE(amount_major, '.', '') AS INTEGER)"
            gross = "CAST(REPLACE(o.gross_major, '.', '') AS INTEGER)"
        else:
            return None
        condition = refund_state + ' = ' + literal(refunded)
        if timing == 'before_report_end':
            condition += ' AND ' + refund_stamp + ' < :end'
        sql = ('WITH refund_totals AS (SELECT ' + order + ', SUM(' + amount + ') AS refunded_cents FROM ' + refunds + ' WHERE ' + condition + ' GROUP BY ' + order + '), customer_totals AS (SELECT o.' + customer + ', SUM(' + gross + ' - COALESCE(r.refunded_cents, 0)) AS net_cents FROM ' + orders + ' AS o' + extra + ' LEFT JOIN refund_totals AS r ON r.' + order + ' = o.' + order + ' WHERE o.' + state + ' = ' + literal(paid) + ' AND o.' + stamp + ' >= :start AND o.' + stamp + ' < :end GROUP BY o.' + customer + ') SELECT c.' + customer + ' AS customer_id, CAST(COALESCE(t.net_cents, 0) AS INTEGER) AS net_cents FROM ' + customers + ' AS c LEFT JOIN customer_totals AS t ON t.' + customer + ' = c.' + customer + ' ORDER BY c.' + customer + ' ASC')
        return {'sql': sql, 'parameters': dict(parameters)}
    if kind == 'inventory_at_cutoff':
        if set(parameters) != {'cutoff'} or observation.get('output_columns') != ['sku', 'warehouse', 'quantity']:
            return None
        if rules.get('missing_snapshot') != 0 or rules.get('latest_order') != ['observed_at', 'sequence']:
            return None
        metric = rules.get('metric')
        if metric not in ['on_hand', 'available']:
            return None
        if has('tracked_pairs', ['sku', 'warehouse']):
            pairs, sku, warehouse = 'tracked_pairs', 'sku', 'warehouse'
            reservations, units, opened, closed = 'reservations', 'quantity', 'created_at', 'released_at'
            if has('snapshots', ['sku', 'warehouse', 'observed_at', 'sequence', 'on_hand']):
                quantity = 'COALESCE((SELECT s.on_hand FROM snapshots AS s WHERE s.sku = p.sku AND s.warehouse = p.warehouse AND s.observed_at <= :cutoff ORDER BY s.observed_at DESC, s.sequence DESC LIMIT 1), 0)'
            elif has('stock_events', ['sku', 'warehouse', 'event_at', 'delta_units']):
                quantity = 'COALESCE((SELECT SUM(e.delta_units) FROM stock_events AS e WHERE e.sku = p.sku AND e.warehouse = p.warehouse AND e.event_at <= :cutoff), 0)'
            else:
                return None
        elif has('catalogue_pairs', ['item_code', 'site_code']) and has('stock_observations', ['observation_key', 'item_code', 'site_code', 'recorded_at', 'revision']) and has('stock_levels', ['observation_key', 'units']):
            pairs, sku, warehouse = 'catalogue_pairs', 'item_code', 'site_code'
            reservations, units, opened, closed = 'allocations', 'units', 'opened_at', 'closed_at'
            quantity = 'COALESCE((SELECT l.units FROM stock_observations AS s JOIN stock_levels AS l ON l.observation_key = s.observation_key WHERE s.item_code = p.item_code AND s.site_code = p.site_code AND s.recorded_at <= :cutoff ORDER BY s.recorded_at DESC, s.revision DESC LIMIT 1), 0)'
        else:
            return None
        if metric == 'available':
            if not has(reservations, [sku, warehouse, units, opened, closed]):
                return None
            if rules.get('active_reservations') != 'created_at<=cutoff and (released_at is null or released_at>cutoff)':
                return None
            quantity += ' - COALESCE((SELECT SUM(r.' + units + ') FROM ' + reservations + ' AS r WHERE r.' + sku + ' = p.' + sku + ' AND r.' + warehouse + ' = p.' + warehouse + ' AND r.' + opened + ' <= :cutoff AND (r.' + closed + ' IS NULL OR r.' + closed + ' > :cutoff)), 0)'
        sql = 'SELECT p.' + sku + ' AS sku, p.' + warehouse + ' AS warehouse, CAST(' + quantity + ' AS INTEGER) AS quantity FROM ' + pairs + ' AS p ORDER BY p.' + sku + ' ASC, p.' + warehouse + ' ASC'
        return {'sql': sql, 'parameters': dict(parameters)}
    return None