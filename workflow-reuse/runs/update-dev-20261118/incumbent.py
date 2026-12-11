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
        if not has('customers', ['customer_id']) or not has('orders', ['order_id', 'customer_id', 'state', 'ordered_at', 'gross_cents']) or not has('refunds', ['order_id', 'state', 'created_at', 'cents']):
            return None
        paid = rules.get('paid_state')
        refunded = rules.get('refund_state')
        timing = rules.get('refund_time')
        if not isinstance(paid, str) or not isinstance(refunded, str) or timing not in ['all_successful', 'before_report_end'] or rules.get('include_zero_customers') is not True:
            return None
        condition = 'state = ' + literal(refunded)
        if timing == 'before_report_end':
            condition += ' AND created_at < :end'
        sql = ('WITH refund_totals AS (SELECT order_id, SUM(cents) AS refunded_cents FROM refunds WHERE ' + condition + ' GROUP BY order_id), customer_totals AS (SELECT o.customer_id, SUM(o.gross_cents - COALESCE(r.refunded_cents, 0)) AS net_cents FROM orders AS o LEFT JOIN refund_totals AS r ON r.order_id = o.order_id WHERE o.state = ' + literal(paid) + ' AND o.ordered_at >= :start AND o.ordered_at < :end GROUP BY o.customer_id) SELECT c.customer_id AS customer_id, CAST(COALESCE(t.net_cents, 0) AS INTEGER) AS net_cents FROM customers AS c LEFT JOIN customer_totals AS t ON t.customer_id = c.customer_id ORDER BY c.customer_id ASC')
        return {'sql': sql, 'parameters': dict(parameters)}
    if kind == 'inventory_at_cutoff':
        if set(parameters) != {'cutoff'} or observation.get('output_columns') != ['sku', 'warehouse', 'quantity']:
            return None
        if not has('tracked_pairs', ['sku', 'warehouse']):
            return None
        if rules.get('missing_snapshot') != 0 or rules.get('latest_order') != ['observed_at', 'sequence']:
            return None
        if not has('snapshots', ['sku', 'warehouse', 'observed_at', 'sequence', 'on_hand']):
            return None
        metric = rules.get('metric')
        if metric not in ['on_hand', 'available']:
            return None
        quantity = 'COALESCE((SELECT s.on_hand FROM snapshots AS s WHERE s.sku = p.sku AND s.warehouse = p.warehouse AND s.observed_at <= :cutoff ORDER BY s.observed_at DESC, s.sequence DESC LIMIT 1), 0)'
        if metric == 'available':
            if not has('reservations', ['sku', 'warehouse', 'quantity', 'created_at', 'released_at']):
                return None
            if rules.get('active_reservations') != 'created_at<=cutoff and (released_at is null or released_at>cutoff)':
                return None
            quantity += ' - COALESCE((SELECT SUM(r.quantity) FROM reservations AS r WHERE r.sku = p.sku AND r.warehouse = p.warehouse AND r.created_at <= :cutoff AND (r.released_at IS NULL OR r.released_at > :cutoff)), 0)'
        sql = 'SELECT p.sku AS sku, p.warehouse AS warehouse, CAST(' + quantity + ' AS INTEGER) AS quantity FROM tracked_pairs AS p ORDER BY p.sku ASC, p.warehouse ASC'
        return {'sql': sql, 'parameters': dict(parameters)}
    return None