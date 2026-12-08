import io
from collections import defaultdict
from datetime import datetime, time, timedelta

import pytz
from markupsafe import Markup, escape

from odoo import _, api, fields, models
from odoo.exceptions import UserError, ValidationError
from odoo.tools import format_date

BUCKETS = range(1, 6)
GROUP_BY = [('warehouse', 'Warehouse'), ('location', 'Location'), ('company', 'Company')]
COST_BASIS = [('receipt', 'Receipt cost (FIFO)'), ('cost', 'Current product cost'), ('price', 'Sales price')]


class AxsStockAgeing(models.Model):
    """One ageing analysis: its options, the computed lines and the totals."""
    _name = 'axs.stock.ageing'
    _description = 'Inventory Ageing Analysis'
    _order = 'create_date desc, id desc'

    name = fields.Char(required=True, default='/')
    user_id = fields.Many2one('res.users', string='Prepared By', default=lambda self: self.env.user, required=True,
                              index=True)
    company_id = fields.Many2one('res.company', required=True, index=True, default=lambda self: self.env.company)
    currency_id = fields.Many2one(related='company_id.currency_id')
    date = fields.Date(string='Ageing Date', required=True, default=fields.Date.context_today,
                       help='Stock on hand at the end of this day is aged from the date it was received.')
    bucket_mode = fields.Selection([('period', 'Equal periods'), ('custom', 'Custom ranges')], string='Buckets',
                                   required=True, default='period')
    period_length = fields.Integer(string='Period Length (days)', default=30)
    bound_1 = fields.Integer(string='Bucket 1 up to', default=30)
    bound_2 = fields.Integer(string='Bucket 2 up to', default=60)
    bound_3 = fields.Integer(string='Bucket 3 up to', default=90)
    bound_4 = fields.Integer(string='Bucket 4 up to', default=120)
    group_by = fields.Selection(GROUP_BY, string='Stock Grouped By', required=True, default='warehouse',
                                help='Warehouse: transfers inside a warehouse keep the age. Location: every location '
                                     'is aged on its own. Company: all warehouses together.')
    cost_basis = fields.Selection(COST_BASIS, required=True, default='receipt',
                                  help='Receipt cost: each received quantity keeps the unit price of its receipt '
                                       '(the product cost when the receipt has none).')
    idle_days = fields.Integer(string='Idle After (days)', default=90,
                               help='Stock with no outgoing movement for this number of days is marked as idle.')
    warehouse_ids = fields.Many2many('stock.warehouse', string='Warehouses')
    location_ids = fields.Many2many('stock.location', string='Locations', domain=[('usage', '=', 'internal')])
    category_ids = fields.Many2many('product.category', string='Product Categories')
    product_ids = fields.Many2many('product.product', string='Products')
    pinned = fields.Boolean(string='Keep', help='Kept analyses are never deleted by the automatic clean-up.')
    line_ids = fields.One2many('axs.stock.ageing.line', 'ageing_id', string='Lines')
    line_count = fields.Integer(compute='_compute_totals', store=True)
    quantity = fields.Float(compute='_compute_totals', store=True, digits='Product Unit of Measure')
    value = fields.Monetary(compute='_compute_totals', store=True)
    value_1 = fields.Monetary(compute='_compute_totals', store=True)
    value_2 = fields.Monetary(compute='_compute_totals', store=True)
    value_3 = fields.Monetary(compute='_compute_totals', store=True)
    value_4 = fields.Monetary(compute='_compute_totals', store=True)
    value_5 = fields.Monetary(compute='_compute_totals', store=True)
    idle_value = fields.Monetary(compute='_compute_totals', store=True, string='Idle Stock Value')
    duration = fields.Float(string='Computed In (s)', readonly=True, digits=(16, 2))
    label_1 = fields.Char(compute='_compute_labels')
    label_2 = fields.Char(compute='_compute_labels')
    label_3 = fields.Char(compute='_compute_labels')
    label_4 = fields.Char(compute='_compute_labels')
    label_5 = fields.Char(compute='_compute_labels')
    filters_text = fields.Char(compute='_compute_filters_text', string='Filters')
    summary_html = fields.Html(compute='_compute_summary_html', sanitize=False, string='Summary')

    _period_positive = models.Constraint(
        'CHECK(period_length > 0)',
        'The period length must be at least one day.',
    )
    _idle_positive = models.Constraint(
        'CHECK(idle_days >= 0)',
        'The idle threshold cannot be negative.',
    )

    # ---------------------------------------------------------------- options
    @api.constrains('bucket_mode', 'bound_1', 'bound_2', 'bound_3', 'bound_4')
    def _check_bounds(self):
        for rec in self.filtered(lambda r: r.bucket_mode == 'custom'):
            bounds = [rec.bound_1, rec.bound_2, rec.bound_3, rec.bound_4]
            if bounds[0] < 0 or any(low >= high for low, high in zip(bounds, bounds[1:])):
                raise ValidationError(_('Custom ranges must be increasing, for example 30, 60, 90 and 180 days.'))

    def _axs_bounds(self):
        self.ensure_one()
        if self.bucket_mode == 'custom':
            return [self.bound_1, self.bound_2, self.bound_3, self.bound_4]
        return [self.period_length * i for i in range(1, 5)]

    @api.depends('bucket_mode', 'period_length', 'bound_1', 'bound_2', 'bound_3', 'bound_4')
    def _compute_labels(self):
        for rec in self:
            bounds = rec._axs_bounds() if rec.period_length > 0 or rec.bucket_mode == 'custom' else [30, 60, 90, 120]
            low = 0
            for index, bound in enumerate(bounds, start=1):
                rec['label_%s' % index] = '%s-%s' % (low, bound)
                low = bound + 1
            rec.label_5 = _('Over %s') % bounds[-1]

    def _axs_labels(self):
        self.ensure_one()
        return [self['label_%s' % i] for i in BUCKETS]

    @api.depends('warehouse_ids', 'location_ids', 'category_ids', 'product_ids', 'group_by', 'cost_basis')
    def _compute_filters_text(self):
        for rec in self:
            parts = []
            for label, records in ((_('Warehouses'), rec.warehouse_ids), (_('Locations'), rec.location_ids),
                                   (_('Categories'), rec.category_ids), (_('Products'), rec.product_ids)):
                if records:
                    names = records[:5].mapped('display_name')
                    more = len(records) - 5
                    parts.append('%s: %s%s' % (label, ', '.join(names), _(' and %s more') % more if more > 0 else ''))
            rec.filters_text = '; '.join(parts) or _('All stock')

    @api.depends('line_ids.quantity', 'line_ids.value', 'line_ids.is_idle')
    def _compute_totals(self):
        for rec in self:
            lines = rec.line_ids
            rec.line_count = len(lines)
            rec.quantity = sum(lines.mapped('quantity'))
            rec.value = sum(lines.mapped('value'))
            for i in BUCKETS:
                rec['value_%s' % i] = sum(lines.mapped('value_%s' % i))
            rec.idle_value = sum(lines.filtered('is_idle').mapped('value'))

    @api.depends('value', 'value_1', 'value_2', 'value_3', 'value_4', 'value_5', 'label_1')
    def _compute_summary_html(self):
        colors = ['#2f9e6f', '#7cb342', '#f2b63c', '#f08c3a', '#d9534f']
        for rec in self:
            total = rec.value or 0.0
            cells = Markup('')
            bar = Markup('')
            for i, label in zip(BUCKETS, rec._axs_labels()):
                value = rec['value_%s' % i]
                share = (value / total * 100.0) if total else 0.0
                amount = rec.currency_id.format(value) if rec.currency_id else '%.2f' % value
                cells += Markup(
                    '<div class="col text-center"><div class="text-muted small">%s</div>'
                    '<div class="fw-bold">%s</div><div class="small">%s%%</div></div>') % (
                    _('%s days') % label, amount, '%.1f' % share)
                if share:
                    bar += Markup('<div style="width:%s%%;background:%s" title="%s"></div>') % (
                        '%.2f' % share, colors[i - 1], label)
            rec.summary_html = Markup(
                '<div class="o_axs_ageing_summary"><div class="d-flex rounded overflow-hidden mb-3" '
                'style="height:14px;background:#e9ecef">%s</div><div class="row g-2">%s</div></div>') % (bar, cells)

    # ---------------------------------------------------------------- computation
    def _axs_scope_locations(self):
        """Internal locations in scope, and the key each one is aged under."""
        self.ensure_one()
        Location = self.env['stock.location'].with_context(active_test=False)
        domain = [('usage', '=', 'internal'), ('company_id', 'in', [self.company_id.id, False])]
        if self.warehouse_ids:
            domain += [('warehouse_id', 'in', self.warehouse_ids.ids)]
        if self.location_ids:
            domain += [('id', 'child_of', self.location_ids.ids)]
        locations = Location.search(domain)
        keys = {}
        for location in locations.read(['warehouse_id']):
            if self.group_by == 'location':
                keys[location['id']] = (location['id'], location['warehouse_id'] and location['warehouse_id'][0])
            elif self.group_by == 'warehouse':
                keys[location['id']] = (False, location['warehouse_id'] and location['warehouse_id'][0])
            else:
                keys[location['id']] = (False, False)
        return keys

    def _axs_product_domain(self):
        self.ensure_one()
        domain = []
        if self.category_ids:
            domain += [('product_id.categ_id', 'child_of', self.category_ids.ids)]
        if self.product_ids:
            domain += [('product_id', 'in', self.product_ids.ids)]
        return domain

    def _axs_storable(self, product_ids):
        Product = self.env['product.product'].with_context(active_test=False)
        if 'is_storable' in Product._fields:
            domain = [('is_storable', '=', True)]
        else:
            domain = [('type', '=', 'product')]
        return set(Product.search([('id', 'in', list(product_ids))] + domain).ids)

    def _axs_end_of_day(self):
        tz = pytz.timezone(self.env.user.tz or self.env.context.get('tz') or 'UTC')
        local = tz.localize(datetime.combine(self.date + timedelta(days=1), time.min))
        return local.astimezone(pytz.UTC).replace(tzinfo=None), tz

    def _axs_move_lines(self, location_ids):
        """Done move lines entering or leaving the scope, up to the ageing date (one read)."""
        MoveLine = self.env['stock.move.line']
        end, _tz = self._axs_end_of_day()
        domain = [('state', '=', 'done'), ('date', '<', end),
                  '|', ('location_id', 'in', location_ids), ('location_dest_id', 'in', location_ids)]
        domain += self._axs_product_domain()
        new_api = 'quantity_product_uom' in MoveLine._fields
        qty_field = 'quantity_product_uom' if new_api else 'qty_done'
        fields_list = ['product_id', 'location_id', 'location_dest_id', 'date', 'move_id', qty_field]
        if not new_api:
            fields_list.append('product_uom_id')
        rows = MoveLine.search_read(domain, fields_list, order='date, id', load=None)  # ids only: no display names
        if not new_api:
            # Odoo 16: done quantity in the unit of the line
            products = self.env['product.product'].browse({r['product_id'] for r in rows}).with_context(
                active_test=False)
            product_uom = {p.id: p.uom_id for p in products}
            uoms = {}
            for row in rows:
                line_uom = row['product_uom_id']
                target = product_uom[row['product_id']]
                if line_uom and line_uom != target.id:
                    uom = uoms.setdefault(line_uom, self.env['uom.uom'].browse(line_uom))
                    row['qty'] = uom._compute_quantity(row[qty_field], target, round=False)
                else:
                    row['qty'] = row[qty_field]
        else:
            for row in rows:
                row['qty'] = row[qty_field]
        return rows

    def _axs_compute(self):
        """Rebuild the lines: quantity on hand at the ageing date, split by age (FIFO)."""
        self.ensure_one()
        started = datetime.now()
        keys = self._axs_scope_locations()
        self.line_ids.unlink()
        if not keys:
            self.duration = (datetime.now() - started).total_seconds()
            return
        rows = self._axs_move_lines(list(keys))
        _end, tz = self._axs_end_of_day()
        storable = self._axs_storable({r['product_id'] for r in rows})
        incoming = defaultdict(list)  # (product, location, warehouse) -> [(date, qty, move)]
        balance = defaultdict(float)
        last_out = {}
        for row in rows:
            product = row['product_id']
            if product not in storable:
                continue
            src = keys.get(row['location_id'])
            dst = keys.get(row['location_dest_id'])
            if src == dst:
                continue  # inside the same group: the stock keeps its age
            day = pytz.UTC.localize(row['date']).astimezone(tz).date()
            qty = row['qty']
            if dst is not None:
                key = (product,) + dst
                incoming[key].append((day, qty, row['move_id']))
                balance[key] += qty
            if src is not None:
                key = (product,) + src
                balance[key] -= qty
                last_out[key] = day
        on_hand = {key: qty for key, qty in balance.items() if abs(qty) > 1e-6}
        self._axs_create_lines(on_hand, incoming, last_out)
        self.duration = (datetime.now() - started).total_seconds()

    def _axs_unit_costs(self, product_ids, move_ids):
        Product = self.env['product.product'].with_context(active_test=False).with_company(self.company_id)
        products = Product.browse(product_ids)
        if self.cost_basis == 'price':
            product_cost = {p.id: p.lst_price for p in products}
        else:
            product_cost = {p.id: p.standard_price for p in products}
        move_cost = {}
        if self.cost_basis == 'receipt' and move_ids:
            for move in self.env['stock.move'].browse(move_ids).read(['price_unit']):
                if move['price_unit']:
                    move_cost[move['id']] = abs(move['price_unit'])
        return product_cost, move_cost

    def _axs_create_lines(self, on_hand, incoming, last_out):
        bounds = self._axs_bounds()
        products = {key[0] for key in on_hand}
        used_moves = set()
        allocations = {}
        for key, qty in on_hand.items():
            chunks = []
            remaining = qty
            receipts = incoming.get(key, [])
            # FIFO: what is left is the newest stock
            for day, received, move in reversed(receipts):
                if remaining <= 1e-9:
                    break
                take = min(received, remaining)
                if take <= 0:
                    continue
                chunks.append((day, take, move))
                used_moves.add(move)
                remaining -= take
            if remaining > 1e-9 and receipts:
                chunks.append((receipts[0][0], remaining, receipts[0][2]))
            elif remaining > 1e-9:
                chunks.append((self.date, remaining, False))
            allocations[key] = chunks
        product_cost, move_cost = self._axs_unit_costs(list(products), [m for m in used_moves if m])
        categories = {p['id']: p['categ_id'] and p['categ_id'][0] for p in self.env['product.product'].with_context(
            active_test=False).browse(list(products)).read(['categ_id'])}
        values = []
        for key, qty in on_hand.items():
            product, location, warehouse = key
            line = {'ageing_id': self.id, 'product_id': product, 'categ_id': categories.get(product),
                    'location_id': location, 'warehouse_id': warehouse, 'quantity': qty}
            for i in BUCKETS:
                line['qty_%s' % i] = 0.0
                line['value_%s' % i] = 0.0
            if qty < 0:
                # negative stock: no age, valued at the product cost
                line['value'] = qty * product_cost.get(product, 0.0)
                line['is_negative'] = True
                values.append(line)
                continue
            total_value = 0.0
            weighted_age = 0.0
            oldest = None
            for day, take, move in allocations[key]:
                age = max((self.date - day).days, 0)
                bucket = next((i for i, bound in enumerate(bounds, start=1) if age <= bound), 5)
                cost = move_cost.get(move, product_cost.get(product, 0.0))
                line['qty_%s' % bucket] += take
                line['value_%s' % bucket] += take * cost
                total_value += take * cost
                weighted_age += take * age
                oldest = day if oldest is None or day < oldest else oldest
            line['value'] = total_value
            line['avg_age'] = weighted_age / qty if qty else 0.0
            line['oldest_date'] = oldest
            out = last_out.get(key)
            line['last_out_date'] = out
            line['idle_days'] = (self.date - (out or oldest)).days if (out or oldest) else 0
            line['is_idle'] = line['idle_days'] >= self.idle_days
            values.append(line)
        if values:
            self.env['axs.stock.ageing.line'].create(values)

    def action_recompute(self):
        for rec in self:
            rec._axs_compute()
        return True

    # ---------------------------------------------------------------- actions
    def action_open_lines(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('axs_stock_ageing.action_stock_ageing_lines')
        views = self._axs_views()
        action.update({
            'name': _('Inventory Ageing as of %s') % format_date(self.env, self.date),
            'domain': [('ageing_id', '=', self.id)],
            'context': {'axs_ageing_id': self.id, 'search_default_has_stock': 1},
            'views': [(views['list'], self._axs_list_type()), (views['pivot'], 'pivot'), (views['graph'], 'graph'),
                      (self.env.ref('axs_stock_ageing.view_stock_ageing_line_form').id, 'form')],
        })
        action.pop('view_id', None)
        return action

    @api.model
    def _axs_list_type(self):
        return 'list' if 'list' in dict(self.env['ir.ui.view']._fields['type'].selection) else 'tree'

    def _axs_views(self):
        """List, pivot and graph views whose bucket columns carry the ranges of this analysis.

        One variant per set of ranges, inheriting the module views (removed with the module)."""
        self.ensure_one()
        View = self.env['ir.ui.view'].sudo()
        labels = self._axs_labels()
        key = '|'.join(labels)
        result = {}
        for view_type in ('list', 'pivot', 'graph'):
            base = self.env.ref('axs_stock_ageing.view_stock_ageing_line_%s' % view_type)
            name = 'axs.stock.ageing.line.%s [%s]' % (view_type, key)
            view = View.search([('name', '=', name), ('model', '=', 'axs.stock.ageing.line'),
                                ('inherit_id', '=', base.id)], limit=1)
            if not view:
                parts = []
                for i, label in zip(BUCKETS, labels):
                    for prefix, text in (('qty', _('Qty %s')), ('value', _('Value %s'))):
                        parts.append('<xpath expr="//field[@name=\'%s_%s\']" position="attributes">'
                                     '<attribute name="string">%s</attribute></xpath>' % (
                                         prefix, i, escape(text % label)))
                arch = '<data>%s</data>' % ''.join(parts)
                if view_type == 'graph':
                    arch = '<data>%s</data>' % ''.join(p for p in parts if "'value_5'" in p)
                elif view_type == 'pivot':
                    arch = '<data>%s</data>' % ''.join(p for p in parts if "'value_" in p)
                view = View.create({'name': name, 'model': 'axs.stock.ageing.line', 'inherit_id': base.id,
                                    'mode': 'primary', 'arch': arch, 'priority': 99})
            result[view_type] = view.id
        return result

    def action_print_pdf(self):
        self.ensure_one()
        return self.env.ref('axs_stock_ageing.action_report_stock_ageing').report_action(self)

    def action_export_xlsx(self):
        self.ensure_one()
        content = self._axs_xlsx()
        name = '%s.xlsx' % (self.name or 'inventory_ageing').replace('/', '-')
        attachment = self.env['ir.attachment'].create({
            'name': name, 'raw': content, 'res_model': self._name, 'res_id': self.id,
            'mimetype': 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
        })
        return {'type': 'ir.actions.act_url', 'url': '/web/content/%s?download=true' % attachment.id,
                'target': 'self'}

    def action_toggle_pinned(self):
        for rec in self:
            rec.pinned = not rec.pinned
        return True

    @api.model
    def _axs_autovacuum(self):
        """Delete analyses older than the configured number of days, except kept ones."""
        params = self.env['ir.config_parameter'].sudo()
        getter = getattr(params, 'get_param', None) or params.get_str  # Odoo 20 renamed the getter
        days = int(getter('axs_stock_ageing.keep_days', '30') or 0)
        if days <= 0:
            return
        limit = fields.Datetime.now() - timedelta(days=days)
        self.sudo().search([('pinned', '=', False), ('create_date', '<', limit)]).unlink()

    # ---------------------------------------------------------------- outputs
    def _axs_report_lines(self):
        self.ensure_one()
        return self.line_ids.sorted(lambda l: (l.warehouse_id.name or '', l.location_id.complete_name or '',
                                               l.categ_id.complete_name or '', l.product_id.display_name or ''))

    def _axs_xlsx(self):
        self.ensure_one()
        try:
            import xlsxwriter
        except ImportError as error:
            raise UserError(_('The Python library xlsxwriter is required for Excel files.')) from error
        output = io.BytesIO()
        book = xlsxwriter.Workbook(output, {'in_memory': True})
        title = book.add_format({'bold': True, 'font_size': 14, 'font_color': '#18244a'})
        muted = book.add_format({'font_color': '#6c757d'})
        head = book.add_format({'bold': True, 'bg_color': '#18244a', 'font_color': '#ffffff', 'border': 1,
                                'text_wrap': True, 'valign': 'vcenter'})
        number = book.add_format({'num_format': '#,##0.00'})
        money = book.add_format({'num_format': '#,##0.00'})
        total_num = book.add_format({'bold': True, 'num_format': '#,##0.00', 'top': 2})
        total_txt = book.add_format({'bold': True, 'top': 2})
        date_fmt = book.add_format({'num_format': 'yyyy-mm-dd'})
        labels = self._axs_labels()

        sheet = book.add_worksheet(_('Ageing'))
        sheet.write(0, 0, _('Inventory Ageing as of %s') % format_date(self.env, self.date), title)
        sheet.write(1, 0, '%s, %s' % (self.company_id.name, self.currency_id.name), muted)
        sheet.write(2, 0, '%s: %s' % (_('Filters'), self.filters_text), muted)
        sheet.write(3, 0, '%s: %s; %s: %s' % (
            _('Grouped by'), dict(self._fields['group_by']._description_selection(self.env))[self.group_by],
            _('Valuation'), dict(self._fields['cost_basis']._description_selection(self.env))[self.cost_basis]),
            muted)
        columns = [_('Reference'), _('Product'), _('Category'), _('Warehouse'), _('Location'), _('Unit'),
                   _('Unit Cost'), _('Quantity'), _('Value')]
        for label in labels:
            columns += [_('Qty %s') % label, _('Value %s') % label]
        columns += [_('Average Age (days)'), _('Oldest Receipt'), _('Last Outgoing'), _('Days Without Outgoing'),
                    _('Idle')]
        header_row = 5
        for col, name in enumerate(columns):
            sheet.write(header_row, col, name, head)
        sheet.set_row(header_row, 32)
        row = header_row
        for line in self._axs_report_lines():
            row += 1
            data = [line.product_id.default_code or '', line.product_id.name, line.categ_id.complete_name or '',
                    line.warehouse_id.name or '', line.location_id.complete_name or '', line.uom_id.name or '']
            for col, item in enumerate(data):
                sheet.write(row, col, item)
            sheet.write_number(row, 6, line.unit_cost, money)
            sheet.write_number(row, 7, line.quantity, number)
            sheet.write_number(row, 8, line.value, money)
            col = 9
            for i in BUCKETS:
                sheet.write_number(row, col, line['qty_%s' % i], number)
                sheet.write_number(row, col + 1, line['value_%s' % i], money)
                col += 2
            sheet.write_number(row, col, line.avg_age, number)
            for offset, value in ((1, line.oldest_date), (2, line.last_out_date)):
                if value:
                    sheet.write_datetime(row, col + offset, datetime.combine(value, time.min), date_fmt)
            sheet.write_number(row, col + 3, line.idle_days)
            sheet.write(row, col + 4, _('Yes') if line.is_idle else '')
        total_row = row + 1
        sheet.write(total_row, 0, _('Total'), total_txt)
        for col in range(1, 7):
            sheet.write_blank(total_row, col, None, total_txt)
        sum_columns = [8] + [9 + 2 * (i - 1) + 1 for i in BUCKETS]
        for col in sum_columns:
            letter = xlsxwriter.utility.xl_col_to_name(col)
            formula = '=SUBTOTAL(9,%s%s:%s%s)' % (letter, header_row + 2, letter, max(total_row, header_row + 2))
            sheet.write_formula(total_row, col, formula, total_num,
                                sum(self.line_ids.mapped('value' if col == 8 else 'value_%s' % (
                                    (col - 9) // 2 + 1))))
        sheet.set_landscape()
        sheet.set_paper(9)
        sheet.fit_to_pages(1, 0)
        sheet.repeat_rows(header_row)
        sheet.freeze_panes(header_row + 1, 2)
        sheet.autofilter(header_row, 0, max(row, header_row), len(columns) - 1)
        sheet.set_column(0, 0, 14)
        sheet.set_column(1, 1, 34)
        sheet.set_column(2, 4, 20)
        sheet.set_column(5, 5, 8)
        sheet.set_column(6, len(columns) - 1, 13)

        summary = book.add_worksheet(_('By Category'))
        summary.write(0, 0, _('Stock value by category and age'), title)
        heads = [_('Category'), _('Value')] + labels + [_('Idle Value')]
        for col, name in enumerate(heads):
            summary.write(2, col, name, head)
        by_category = defaultdict(lambda: [0.0] * 7)
        for line in self.line_ids:
            item = by_category[line.categ_id.complete_name or _('Undefined')]
            item[0] += line.value
            for i in BUCKETS:
                item[i] += line['value_%s' % i]
            item[6] += line.value if line.is_idle else 0.0
        row = 2
        for name in sorted(by_category):
            row += 1
            summary.write(row, 0, name)
            for col, value in enumerate(by_category[name], start=1):
                summary.write_number(row, col, value, money)
        summary.write(row + 1, 0, _('Total'), total_txt)
        for col in range(1, 8):
            letter = xlsxwriter.utility.xl_col_to_name(col)
            summary.write_formula(row + 1, col, '=SUM(%s4:%s%s)' % (letter, letter, max(row + 1, 4)), total_num,
                                  sum(item[col - 1] for item in by_category.values()))
        summary.set_landscape()
        summary.fit_to_pages(1, 0)
        summary.set_column(0, 0, 36)
        summary.set_column(1, 7, 15)
        book.close()
        return output.getvalue()


class AxsStockAgeingLine(models.Model):
    _name = 'axs.stock.ageing.line'
    _description = 'Inventory Ageing Line'
    _order = 'value desc, id'
    _rec_name = 'product_id'

    ageing_id = fields.Many2one('axs.stock.ageing', required=True, ondelete='cascade', index=True)
    company_id = fields.Many2one(related='ageing_id.company_id', store=True, index=True)
    currency_id = fields.Many2one(related='ageing_id.currency_id')
    product_id = fields.Many2one('product.product', required=True, index=True)
    default_code = fields.Char(related='product_id.default_code', string='Reference')
    categ_id = fields.Many2one('product.category', string='Category', index=True)
    uom_id = fields.Many2one(related='product_id.uom_id', string='Unit')
    warehouse_id = fields.Many2one('stock.warehouse', index=True)
    location_id = fields.Many2one('stock.location')
    quantity = fields.Float(digits='Product Unit of Measure')
    value = fields.Monetary()
    unit_cost = fields.Monetary(compute='_compute_unit_cost', string='Unit Cost')
    qty_1 = fields.Float(string='Qty Bucket 1', digits='Product Unit of Measure')
    qty_2 = fields.Float(string='Qty Bucket 2', digits='Product Unit of Measure')
    qty_3 = fields.Float(string='Qty Bucket 3', digits='Product Unit of Measure')
    qty_4 = fields.Float(string='Qty Bucket 4', digits='Product Unit of Measure')
    qty_5 = fields.Float(string='Qty Bucket 5', digits='Product Unit of Measure')
    value_1 = fields.Monetary(string='Value Bucket 1')
    value_2 = fields.Monetary(string='Value Bucket 2')
    value_3 = fields.Monetary(string='Value Bucket 3')
    value_4 = fields.Monetary(string='Value Bucket 4')
    value_5 = fields.Monetary(string='Value Bucket 5')
    avg_age = fields.Float(string='Average Age (days)', digits=(16, 1), aggregator='avg')
    oldest_date = fields.Date(string='Oldest Receipt')
    last_out_date = fields.Date(string='Last Outgoing')
    idle_days = fields.Integer(string='Days Without Outgoing', aggregator='max')
    is_idle = fields.Boolean(string='Idle')
    is_negative = fields.Boolean(string='Negative Stock')
    oldest_has_stock = fields.Boolean(compute='_compute_oldest_has_stock', store=True, string='Oldest Bucket Has Stock')

    @api.depends('qty_5')
    def _compute_oldest_has_stock(self):
        for line in self:
            line.oldest_has_stock = line.qty_5 > 0

    @api.depends('quantity', 'value')
    def _compute_unit_cost(self):
        for line in self:
            line.unit_cost = line.value / line.quantity if line.quantity else 0.0

    def action_open_moves(self):
        self.ensure_one()
        action = self.env['ir.actions.act_window']._for_xml_id('stock.stock_move_line_action')
        domain = [('product_id', '=', self.product_id.id), ('state', '=', 'done')]
        if self.location_id:
            domain += ['|', ('location_id', '=', self.location_id.id), ('location_dest_id', '=', self.location_id.id)]
        elif self.warehouse_id:
            domain += ['|', ('location_id.warehouse_id', '=', self.warehouse_id.id),
                       ('location_dest_id.warehouse_id', '=', self.warehouse_id.id)]
        action.update({'domain': domain, 'context': {'create': False},
                       'name': _('Moves of %s') % self.product_id.display_name})
        return action
