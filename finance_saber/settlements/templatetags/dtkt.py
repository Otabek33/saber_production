"""Filters for «Дт-Кт» (settlements/dtkt.py): a line's, a section's or the report's figures by kind."""

from django import template

from finance_saber.settlements.dtkt import KINDS

register = template.Library()


@register.filter
def kind_cells(item) -> list:
    """Debit and credit of each kind in the table's order: cash, transfers, warehouse, services, VAT, other."""
    return [item.cell(side, kind) for kind in KINDS for side in ("debit", "credit")]


@register.filter
def dtkt_total(report, name: str):
    return report.total(name)


@register.filter
def dtkt_kind_totals(report) -> list:
    return kind_cells(report)
