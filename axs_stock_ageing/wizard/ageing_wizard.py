from odoo import _, api, fields, models

from ..models.stock_ageing import COST_BASIS, GROUP_BY

OPTION_FIELDS = ['bucket_mode', 'period_length', 'bound_1', 'bound_2', 'bound_3', 'bound_4', 'group_by',
                 'cost_basis', 'idle_days']


class AxsStockAgeingWizard(models.TransientModel):
    _name = 'axs.stock.ageing.wizard'
    _description = 'Inventory Ageing Report'

    company_id = fields.Many2one('res.company', required=True, default=lambda self: self.env.company)
    date = fields.Date(string='Ageing Date', required=True, default=fields.Date.context_today)
    bucket_mode = fields.Selection([('period', 'Equal periods'), ('custom', 'Custom ranges')], string='Buckets',
                                   required=True, default='period')
    period_length = fields.Integer(string='Period Length (days)', default=30)
    bound_1 = fields.Integer(string='Up to (days)', default=30)
    bound_2 = fields.Integer(string='Then up to', default=60)
    bound_3 = fields.Integer(string='Then up to ', default=90)
    bound_4 = fields.Integer(string='Then up to  ', default=180)
    group_by = fields.Selection(GROUP_BY, string='Stock Grouped By', required=True, default='warehouse')
    cost_basis = fields.Selection(COST_BASIS, string='Valuation', required=True, default='receipt')
    idle_days = fields.Integer(string='Idle After (days)', default=90)
    warehouse_ids = fields.Many2many('stock.warehouse', string='Warehouses')
    location_ids = fields.Many2many('stock.location', string='Locations')
    category_ids = fields.Many2many('product.category', string='Product Categories')
    product_ids = fields.Many2many('product.product', string='Products')
    preview = fields.Char(compute='_compute_preview', string='Columns')

    @api.model
    def default_get(self, fields_list):
        """The options of the user's last analysis are proposed again."""
        values = super().default_get(fields_list)
        last = self.env['axs.stock.ageing'].search([('user_id', '=', self.env.uid)], limit=1)
        if last:
            for name in OPTION_FIELDS:
                if name in fields_list:
                    values[name] = last[name]
        return values

    @api.depends('bucket_mode', 'period_length', 'bound_1', 'bound_2', 'bound_3', 'bound_4')
    def _compute_preview(self):
        for wizard in self:
            if wizard.bucket_mode == 'custom':
                bounds = [wizard.bound_1, wizard.bound_2, wizard.bound_3, wizard.bound_4]
            else:
                bounds = [max(wizard.period_length, 0) * i for i in range(1, 5)]
            low, parts = 0, []
            for bound in bounds:
                parts.append('%s-%s' % (low, bound))
                low = bound + 1
            parts.append(_('over %s') % bounds[-1])
            wizard.preview = ' | '.join(parts)

    def _axs_values(self):
        self.ensure_one()
        values = {name: self[name] for name in OPTION_FIELDS}
        values.update({
            'name': _('Ageing as of %s') % fields.Date.to_string(self.date),
            'company_id': self.company_id.id,
            'date': self.date,
            'warehouse_ids': [(6, 0, self.warehouse_ids.ids)],
            'location_ids': [(6, 0, self.location_ids.ids)],
            'category_ids': [(6, 0, self.category_ids.ids)],
            'product_ids': [(6, 0, self.product_ids.ids)],
        })
        return values

    def _axs_generate(self):
        ageing = self.env['axs.stock.ageing'].create(self._axs_values())
        ageing._axs_compute()
        return ageing

    def action_view(self):
        return self._axs_generate().action_open_lines()

    def action_summary(self):
        ageing = self._axs_generate()
        return {'type': 'ir.actions.act_window', 'res_model': 'axs.stock.ageing', 'res_id': ageing.id,
                'view_mode': 'form', 'target': 'current'}

    def action_pdf(self):
        return self._axs_generate().action_print_pdf()

    def action_xlsx(self):
        return self._axs_generate().action_export_xlsx()
