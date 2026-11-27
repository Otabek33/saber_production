"""Template filters for the landed cost of imports (production/landed.py)."""

from django import template

register = template.Library()


@register.filter
def get_item(mapping, key):
    """A dict's value by key in a template: ``row.costs_usd|get_item:kind``."""
    return mapping.get(key) if hasattr(mapping, "get") else None


@register.filter
def landed_total(report, kind):
    """The month's total of one cost kind, USD."""
    return report.total(kind)
