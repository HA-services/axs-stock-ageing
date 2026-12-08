import io
from datetime import datetime, time, timedelta

from odoo import fields
from odoo.exceptions import AccessError, ValidationError
from odoo.tests import tagged
from odoo.tests.common import TransactionCase


@tagged('post_install', '-at_install', 'axs_ageing')
class TestStockAgeing(TransactionCase):

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        env = cls.env
        cls.today = fields.Date.context_today(env['axs.stock.ageing'])
        cls.warehouse = env['stock.warehouse'].search([('company_id', '=', env.company.id)], limit=1)
        cls.stock = cls.warehouse.lot_stock_id
        cls.shelf = env['stock.location'].create({'name': 'AXS Shelf', 'location_id': cls.stock.id,
                                                  'usage': 'internal'})
        cls.warehouse_2 = env['stock.warehouse'].create({'name': 'AXS Second', 'code': 'AXS2'})
        cls.supplier = env.ref('stock.stock_location_suppliers')
        cls.customer = env.ref('stock.stock_location_customers')
        cls.categ_parent = env['product.category'].create({'name': 'AXS Ageing'})
        cls.categ_child = env['product.category'].create({'name': 'AXS Ageing Child', 'parent_id': cls.categ_parent.id})
        cls.product = cls._product('AXS Aged A', cls.categ_parent, cost=4.0, price=9.0)
        cls.product_b = cls._product('AXS Aged B', cls.categ_child, cost=2.0, price=3.0)
        Product = env['product.product']
        consu = {'type': 'consu'} if 'is_storable' in Product._fields else {'type': 'consu', 'detailed_type': 'consu'}
        cls.consumable = Product.create(dict(name='AXS Consumable', categ_id=cls.categ_parent.id, **consu))

    @classmethod
    def _product(cls, name, categ, cost, price):
        Product = cls.env['product.product']
        values = {'name': name, 'categ_id': categ.id, 'standard_price': cost, 'list_price': price}
        if 'is_storable' in Product._fields:
            values.update(type='consu', is_storable=True)
        else:
            values.update(type='product')
        return Product.create(values)

    def _move(self, product, qty, days_ago, src, dst, price=0.0):
        Move = self.env['stock.move']
        extra = {'name': 'AXS ageing test'} if 'name' in Move._fields else {}
        extra['product_uom' if 'product_uom' in Move._fields else 'uom_id'] = product.uom_id.id
        move = Move.create(dict(extra, **{
            'product_id': product.id,
            'product_uom_qty': qty, 'location_id': src.id, 'location_dest_id': dst.id, 'price_unit': price,
            'company_id': self.env.company.id}))
        move._action_confirm()
        move._action_assign()
        if 'quantity_done' in move._fields:
            move.quantity_done = qty
        else:
            move.quantity = qty
            move.picked = True
        move._action_done()
        when = datetime.combine(self.today - timedelta(days=days_ago), time(12, 0))
        move.write({'date': when})
        move.move_line_ids.write({'date': when})
        return move

    def _ageing(self, **values):
        data = {'product_ids': [(6, 0, (self.product | self.product_b | self.consumable).ids)]}
        data.update(values)
        ageing = self.env['axs.stock.ageing'].create(data)
        ageing._axs_compute()
        return ageing

    def _line(self, ageing, product=None, **domain):
        lines = ageing.line_ids.filtered(lambda l: l.product_id == (product or self.product))
        for key, value in domain.items():
            lines = lines.filtered(lambda l, k=key, v=value: l[k] == v)
        return lines

    # ---------------------------------------------------------------- ageing
    def test_fifo_buckets_and_values(self):
        self._move(self.product, 10, 100, self.supplier, self.stock, price=5.0)
        self._move(self.product, 5, 10, self.supplier, self.stock, price=7.0)
        self._move(self.product, 8, 5, self.stock, self.customer)
        ageing = self._ageing()
        line = self._line(ageing)
        self.assertEqual(len(line), 1)
        self.assertAlmostEqual(line.quantity, 7)
        self.assertAlmostEqual(line.qty_1, 5)  # newest receipt, 10 days
        self.assertAlmostEqual(line.qty_4, 2)  # what is left of the first receipt, 100 days
        self.assertAlmostEqual(line.value_1, 35)
        self.assertAlmostEqual(line.value_4, 10)
        self.assertAlmostEqual(line.value, 45)
        self.assertAlmostEqual(line.unit_cost, 45 / 7, places=2)
        self.assertAlmostEqual(line.avg_age, (5 * 10 + 2 * 100) / 7, places=1)
        self.assertEqual(line.oldest_date, self.today - timedelta(days=100))
        self.assertEqual(line.last_out_date, self.today - timedelta(days=5))
        self.assertEqual(line.idle_days, 5)
        self.assertFalse(line.is_idle)
        self.assertEqual(line.warehouse_id, self.warehouse)
        self.assertAlmostEqual(ageing.value, 45)
        self.assertAlmostEqual(ageing.value_4, 10)
        self.assertIn('0-30', str(ageing.summary_html))

    def test_past_ageing_date(self):
        self._move(self.product, 10, 100, self.supplier, self.stock, price=5.0)
        self._move(self.product, 5, 10, self.supplier, self.stock, price=7.0)
        self._move(self.product, 8, 5, self.stock, self.customer)
        ageing = self._ageing(date=self.today - timedelta(days=50))
        line = self._line(ageing)
        self.assertAlmostEqual(line.quantity, 10)
        self.assertAlmostEqual(line.qty_2, 10)  # 50 days old on that date
        self.assertFalse(line.last_out_date)
        self.assertEqual(line.idle_days, 50)

    def test_custom_ranges_and_labels(self):
        self._move(self.product, 3, 200, self.supplier, self.stock, price=1.0)
        self._move(self.product, 4, 20, self.supplier, self.stock, price=1.0)
        ageing = self._ageing(bucket_mode='custom', bound_1=7, bound_2=14, bound_3=30, bound_4=180)
        line = self._line(ageing)
        self.assertAlmostEqual(line.qty_3, 4)
        self.assertAlmostEqual(line.qty_5, 3)
        self.assertTrue(line.oldest_has_stock)
        self.assertEqual(ageing._axs_labels(), ['0-7', '8-14', '15-30', '31-180', 'Over 180'])
        action = ageing.action_open_lines()
        views = dict((kind, view_id) for view_id, kind in action['views'])
        Line = self.env['axs.stock.ageing.line']
        list_type = ageing._axs_list_type()
        arch = Line.get_view(views[list_type], list_type)['arch']
        self.assertIn('Qty 15-30', arch)
        self.assertIn('Value Over 180', arch)
        self.assertIn('Value 31-180', Line.get_view(views['pivot'], 'pivot')['arch'])
        self.assertIn('Value Over 180', Line.get_view(views['graph'], 'graph')['arch'])
        again = ageing.copy({'line_ids': []}).action_open_lines()
        self.assertEqual(again['views'], action['views'])  # one variant per set of ranges
        with self.assertRaises(ValidationError):
            self.env['axs.stock.ageing'].create({'bucket_mode': 'custom', 'bound_1': 30, 'bound_2': 20,
                                                 'bound_3': 40, 'bound_4': 50})

    def test_period_length(self):
        self._move(self.product, 2, 45, self.supplier, self.stock, price=1.0)
        ageing = self._ageing(period_length=15)
        self.assertEqual(ageing._axs_labels(), ['0-15', '16-30', '31-45', '46-60', 'Over 60'])
        self.assertAlmostEqual(self._line(ageing).qty_3, 2)

    def test_grouping_by_location_and_warehouse(self):
        self._move(self.product, 6, 90, self.supplier, self.stock, price=2.0)
        self._move(self.product, 4, 3, self.stock, self.shelf)
        by_warehouse = self._ageing(group_by='warehouse')
        line = self._line(by_warehouse)
        self.assertEqual(len(line), 1)
        self.assertAlmostEqual(line.qty_3, 6)  # the internal transfer keeps the age
        self.assertFalse(line.last_out_date)
        by_location = self._ageing(group_by='location')
        stock_line = self._line(by_location, location_id=self.stock)
        shelf_line = self._line(by_location, location_id=self.shelf)
        self.assertAlmostEqual(stock_line.qty_3, 2)
        self.assertAlmostEqual(shelf_line.qty_1, 4)  # aged from its arrival on the shelf
        self.assertEqual(stock_line.last_out_date, self.today - timedelta(days=3))
        self._move(self.product, 3, 2, self.shelf, self.warehouse_2.lot_stock_id)
        by_company = self._ageing(group_by='company')
        line = self._line(by_company)
        self.assertEqual(len(line), 1)
        self.assertAlmostEqual(line.quantity, 6)
        self.assertAlmostEqual(line.qty_3, 6)
        self.assertFalse(line.warehouse_id)

    def test_cost_basis(self):
        self._move(self.product, 2, 10, self.supplier, self.stock, price=5.0)
        self._move(self.product, 1, 10, self.supplier, self.stock)  # no receipt price: product cost
        self.assertAlmostEqual(self._line(self._ageing()).value, 2 * 5.0 + 4.0)
        self.assertAlmostEqual(self._line(self._ageing(cost_basis='cost')).value, 3 * 4.0)
        self.assertAlmostEqual(self._line(self._ageing(cost_basis='price')).value, 3 * 9.0)

    def test_filters(self):
        self._move(self.product, 1, 10, self.supplier, self.stock, price=1.0)
        self._move(self.product_b, 2, 10, self.supplier, self.warehouse_2.lot_stock_id, price=1.0)
        self._move(self.consumable, 5, 10, self.supplier, self.stock, price=1.0)
        ageing = self._ageing()
        self.assertEqual(ageing.line_ids.mapped('product_id'), self.product | self.product_b)  # no consumable
        ageing = self._ageing(category_ids=[(6, 0, self.categ_parent.ids)], product_ids=[])
        self.assertIn(self.product_b, ageing.line_ids.mapped('product_id'))  # sub-categories included
        self.assertTrue(set(ageing.line_ids.mapped('categ_id').ids) <= {self.categ_parent.id, self.categ_child.id})
        ageing = self._ageing(warehouse_ids=[(6, 0, self.warehouse_2.ids)])
        self.assertEqual(ageing.line_ids.mapped('product_id'), self.product_b)
        ageing = self._ageing(location_ids=[(6, 0, self.stock.ids)])
        self.assertEqual(ageing.line_ids.mapped('product_id'), self.product)

    def test_idle_and_empty(self):
        self._move(self.product, 3, 200, self.supplier, self.stock, price=1.0)
        ageing = self._ageing(idle_days=150)
        line = self._line(ageing)
        self.assertTrue(line.is_idle)
        self.assertEqual(line.idle_days, 200)
        self.assertAlmostEqual(ageing.idle_value, 3.0)
        empty = self._ageing(product_ids=[(6, 0, self.product_b.ids)])
        self.assertFalse(empty.line_ids)
        self.assertEqual(empty.value, 0)
        self.assertTrue(empty._axs_xlsx())

    def test_negative_stock(self):
        self._move(self.product, 2, 10, self.supplier, self.stock, price=1.0)
        self._move(self.product, 5, 5, self.stock, self.customer)
        line = self._line(self._ageing())
        self.assertAlmostEqual(line.quantity, -3)
        self.assertTrue(line.is_negative)
        self.assertAlmostEqual(line.value, -12.0)
        self.assertAlmostEqual(sum(line['qty_%s' % i] for i in range(1, 6)), 0)

    # ---------------------------------------------------------------- outputs and wizard
    def test_excel_and_pdf(self):
        import openpyxl
        self._move(self.product, 10, 100, self.supplier, self.stock, price=5.0)
        self._move(self.product_b, 4, 40, self.supplier, self.stock, price=2.0)
        ageing = self._ageing()
        action = ageing.action_export_xlsx()
        attachment = self.env['ir.attachment'].browse(int(action['url'].split('/')[3].split('?')[0]))
        book = openpyxl.load_workbook(io.BytesIO(attachment.raw))
        self.assertEqual(book.sheetnames, ['Ageing', 'By Category'])
        sheet = book['Ageing']
        self.assertEqual(sheet.cell(6, 10).value, 'Qty 0-30')
        self.assertEqual(sheet.cell(9, 1).value, 'Total')
        names = {sheet.cell(row, 2).value for row in (7, 8)}
        self.assertEqual(names, {self.product.name, self.product_b.name})
        Report = self.env['ir.actions.report']
        try:
            html = Report._render_qweb_html('axs_stock_ageing.report_stock_ageing', ageing.ids)[0]
        except TypeError:  # Odoo 16
            html = self.env.ref('axs_stock_ageing.action_report_stock_ageing')._render_qweb_html(ageing.ids)[0]
        html = html.decode() if isinstance(html, bytes) else html
        self.assertIn('Inventory Ageing as of', html)
        self.assertIn('AXS Aged B', html)
        self.assertIn('Over 120', html)

    def test_wizard_remembers_options(self):
        self._move(self.product, 1, 10, self.supplier, self.stock, price=1.0)
        Wizard = self.env['axs.stock.ageing.wizard']
        wizard = Wizard.create({'bucket_mode': 'custom', 'bound_1': 10, 'bound_2': 20, 'bound_3': 40,
                                'bound_4': 80, 'group_by': 'location', 'cost_basis': 'cost', 'idle_days': 15,
                                'product_ids': [(6, 0, self.product.ids)]})
        self.assertEqual(wizard.preview, '0-10 | 11-20 | 21-40 | 41-80 | over 80')
        action = wizard.action_view()
        self.assertEqual(action['res_model'], 'axs.stock.ageing.line')
        ageing = self.env['axs.stock.ageing'].browse(action['context']['axs_ageing_id'])
        self.assertEqual(ageing.line_count, 1)
        defaults = Wizard.default_get(['bucket_mode', 'bound_4', 'group_by', 'cost_basis', 'idle_days'])
        self.assertEqual((defaults['bucket_mode'], defaults['bound_4'], defaults['group_by'], defaults['cost_basis'],
                          defaults['idle_days']), ('custom', 80, 'location', 'cost', 15))
        moves = ageing.line_ids.action_open_moves()
        self.assertEqual(self.env['stock.move.line'].search_count(moves['domain']), 1)

    # ---------------------------------------------------------------- security and clean-up
    def test_access(self):
        Users = self.env['res.users'].with_context(no_reset_password=True)
        groups = 'group_ids' if 'group_ids' in Users._fields else 'groups_id'
        user = Users.create({'name': 'AXS Stock User', 'login': 'axs_ageing_user',
                             groups: [(6, 0, self.env.ref('stock.group_stock_user').ids)]})
        manager = Users.create({'name': 'AXS Stock Manager', 'login': 'axs_ageing_manager',
                                groups: [(6, 0, self.env.ref('stock.group_stock_manager').ids)]})
        plain = Users.create({'name': 'AXS Plain', 'login': 'axs_ageing_plain',
                              groups: [(6, 0, self.env.ref('base.group_user').ids)]})
        self._move(self.product, 1, 10, self.supplier, self.stock, price=1.0)
        Ageing = self.env['axs.stock.ageing']
        mine = Ageing.with_user(user).create({'product_ids': [(6, 0, self.product.ids)]})
        mine._axs_compute()
        theirs = Ageing.with_user(manager).create({'product_ids': [(6, 0, self.product.ids)]})
        theirs._axs_compute()
        self.assertEqual(Ageing.with_user(user).search([('id', 'in', (mine | theirs).ids)]), mine)
        self.assertEqual(self.env['axs.stock.ageing.line'].with_user(user).search(
            [('ageing_id', 'in', (mine | theirs).ids)]).mapped('ageing_id'), mine)
        self.assertEqual(Ageing.with_user(manager).search([('id', 'in', (mine | theirs).ids)]), mine | theirs)
        with self.assertRaises(AccessError):
            Ageing.with_user(plain).search([])

    def test_autovacuum(self):
        old = self._ageing()
        kept = self._ageing(pinned=True)
        recent = self._ageing()
        self.env.cr.execute("UPDATE axs_stock_ageing SET create_date = now() - interval '40 days' WHERE id IN %s",
                            [(old.id, kept.id)])
        self.env['axs.stock.ageing']._axs_autovacuum()
        self.assertFalse(old.exists())
        self.assertTrue(kept.exists())
        self.assertTrue(recent.exists())
