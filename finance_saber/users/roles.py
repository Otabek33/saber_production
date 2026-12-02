"""User roles: what each kind of user may see and do.

A role is a Django group. What it may do is set per section of the app (AREAS), action by action: view (opens
its pages; every other action needs it), add, change, cancel, delete, load from Excel, download, close a month… —
each action a fixed set of permissions, so a role never gets half of what a button needs. Finance's sections have
their actions one by one; the others two: view and works. «Works» is a section's standard actions; one that isn't
standard (deleting what others entered) is given by itself.

Every role has a standard access defined here (STANDARD_ACCESS). The superuser
can change a role's access section by section under Administration › Roles and
permissions; those changes are stored (users.RoleAccess), logged
(users.RoleAccessChange) and kept by later updates. After every ``migrate`` (see
apps.py) and every change, each group gets exactly the permissions of its
standard access plus the stored changes. "Reset to standard" removes a role's
changes.

* Superuser — everything, including users, roles and the admin site.
  Not a group: Django's ``is_superuser`` flag, and not editable.
* Finance — the money side: cash desks, bank, the handbook and counterparties,
  exchange rates, the cash plan and collections, sales (sales, clients and their
  payers, plans, imports), purchases (bills, vendors, payments made) and settlements
  with partners; production and stock read-only.
* Planner and Technologist — Production only: daily production and its
  journal, raw materials (stock, receipts, movements), finished goods, recipes
  and norms. Nothing outside Production, not even read-only; the production
  Excel import is the Director's.
* Operator — sales entry: the day's sales (entering, correcting, cancelling)
  and the sales import; clients, debts and sales channels read-only.
* Manager (Director) — every business section, but not users and roles.

Money records are not deleted: they are cancelled instead, so the history stays complete. A few things typed by
mistake may be deleted by those given it (a price, a rate, a compensation, a staff loan entered by hand; plans are
drafts: clearing a cell removes it).
Users who sign up themselves get no role and see nothing until a superuser
gives them one.
"""

from dataclasses import dataclass, field

from django.contrib.auth.models import Group, Permission
from django.db import transaction
from django.db.models import Q, TextChoices
from django.utils.translation import gettext_lazy as _
from django.utils.translation import pgettext_lazy


class Role(TextChoices):
    # The value is the group's name in the database; keep it stable. Labels have their own
    # translation context: "Finance" the role (Финансист) is not "Finance" the menu section.
    FINANCE = "Finance", pgettext_lazy("role", "Finance")
    PLANNER = "Planner", pgettext_lazy("role", "Planner")
    TECHNOLOGIST = "Technologist", pgettext_lazy("role", "Technologist")
    OPERATOR = "Operator", pgettext_lazy("role", "Operator")
    MANAGER = "Manager", pgettext_lazy("role", "Director")


SUPERUSER = "superuser"  # not a group, but offered alongside the roles on the Users page

# One line per role (its standard access) for the Users and Roles pages.
DESCRIPTIONS = {
    SUPERUSER: _("Everything, including users, roles and permissions, cash desk setup and the admin site."),
    Role.FINANCE: _(
        "Cash desks and bank, the handbook and counterparties, exchange rates, the cash plan and collections, "
        "sales and clients. Production and stock: view only."
    ),
    Role.PLANNER: _(
        "Production only: daily production and its journal, raw materials, receipts and stock movements, "
        "finished goods, recipes and norms."
    ),
    Role.TECHNOLOGIST: _(
        "Production only: daily production and its journal, raw materials, receipts and stock movements, "
        "finished goods, recipes and norms."
    ),
    Role.OPERATOR: _("Enters the day's sales and the sales import, and corrects them. Clients and debts: view only."),
    Role.MANAGER: _("Every business section, without users and roles."),
    "": _("Can sign in but sees no data. People who sign up themselves start here."),
}


def role_choices():
    """(value, label) for every role, the superuser last, for role pickers."""
    return [("", _("No role")), *Role.choices, (SUPERUSER, _("Superuser"))]


# --- Sections and their actions ---------------------------------------------------------

EDIT, VIEW, NONE = "edit", "view", ""
CUSTOM = "custom"  # some of a section's actions, not its standard «works»
LEVEL_LABELS = {NONE: _("No access"), VIEW: _("Views"), EDIT: _("Works"), CUSTOM: _("Partly")}

# The menu sections the Roles page groups the sections under, in the menu's order.
GROUPS = [
    ("finance", _("Finance")),
    ("handbooks", _("Handbooks")),
    ("sales", _("Sales")),
    ("production", _("Production")),
    ("purchases", _("Purchases")),
    ("admin", _("Administration")),
]


def _perms(app: str, *names: str) -> frozenset[str]:
    return frozenset(f"{app}.{name}" for name in names)


@dataclass(frozen=True)
class Action:
    """One thing a role may do in a section: see it, add, change, cancel, delete, load from Excel, download…

    ``standard``: part of the section's «works» (what a role given the section to work in gets); an action that
    isn't (deleting what others entered, say) is given one by one on the Roles page.
    """

    key: str  # stored in users.RoleAccess.actions; keep it stable
    label: str
    perms: frozenset[str]
    standard: bool = True


@dataclass(frozen=True)
class Area:
    """A section of the app and what may be done in it.

    A section is a list of actions: «view» opens its pages (every other action needs it), the others enter and
    change its data. A section described by ``view``/``edit`` only has two actions, «view» and «works»; one
    without ``view`` is either not available or available (an import).
    """

    key: str  # stored in users.RoleAccess; keep it stable
    label: str
    view: frozenset[str] = field(default_factory=frozenset)
    edit: frozenset[str] = field(default_factory=frozenset)
    editable: bool = True  # the superuser's sections can't be given to a role
    group: str = "finance"
    steps: tuple = ()  # Action: the section's own actions beyond «view» (else one «works» from ``edit``)

    @property
    def actions(self) -> list[Action]:
        found = [Action(VIEW, _("View"), self.view)] if self.view else []
        return found + (list(self.steps) or [Action(EDIT, _("Works"), self.edit)])

    @property
    def keys(self) -> set[str]:
        return {action.key for action in self.actions}

    @property
    def levels(self) -> list[str]:
        return [NONE, VIEW, EDIT] if self.view else [NONE, EDIT]

    def actions_for(self, level: str) -> frozenset[str]:
        """The actions of a level: none; «view»; «works» — view and every standard action."""
        if level == EDIT:
            return frozenset(action.key for action in self.actions if action.key == VIEW or action.standard)
        if level == VIEW and self.view:
            return frozenset({VIEW})
        return frozenset()

    def normalize(self, value) -> frozenset[str]:
        """A level («", "view", "edit") or a set of actions, as the set of actions: unknown ones dropped, and «view»
        added to any other — nothing can be done in a section that can't be seen."""
        if isinstance(value, str):
            return self.actions_for(value)
        keys = frozenset(value) & self.keys
        if keys and self.view:
            keys |= {VIEW}
        return keys

    def level_of(self, keys) -> str:
        """The actions in one word: no access, views, works (every standard action) or partly."""
        keys = frozenset(keys)
        if not keys:
            return NONE
        if keys == self.actions_for(EDIT):
            return EDIT
        if keys == {VIEW}:
            return VIEW
        return CUSTOM

    def permissions(self, value) -> frozenset[str]:
        keys = self.normalize(value)
        return frozenset(perm for action in self.actions if action.key in keys for perm in action.perms)


AREAS = [
    # --- Finance: each section's actions one by one -------------------------------------------------------------
    Area(
        "cash",
        _("Cash desks and bank"),
        _perms("cashbook", "view_operation", "view_cashdesk"),
        steps=(
            Action("add", _("Add operations"), _perms("cashbook", "add_operation")),
            Action("change", _("Edit operations"), _perms("cashbook", "change_operation")),
            Action("cancel", _("Cancel and restore operations"), _perms("cashbook", "cancel_operation")),
            Action("import", _("Load Excel and bank statements"), _perms("cashbook", "import_operations")),
            Action("export", _("Download to Excel"), _perms("cashbook", "export_operations")),
        ),
    ),
    Area(
        "settlements",
        _("Settlements: «Дт-Кт», compensations, reconciliations"),
        _perms("settlements", "view_openingbalance"),
        steps=(
            Action(
                "change", _("Enter and change"), _perms("settlements", "add_openingbalance", "change_openingbalance")
            ),  # fmt: skip
            Action("delete_compensation", _("Delete compensations"), _perms("settlements", "delete_compensation")),
            Action(
                "delete_opening",
                _("Delete opening balances"),
                _perms("settlements", "delete_openingbalance"),
                standard=False,
            ),  # fmt: skip
            Action("import", _("Load from the workbook"), _perms("settlements", "import_settlements")),
            Action("export", _("Download to Excel"), _perms("settlements", "export_settlements")),
        ),
    ),
    Area(
        "transfer_prices",
        _("Transfer prices of group distributors"),
        _perms("production", "view_transferprice"),
        steps=(
            Action(
                "change", _("Add and change prices"), _perms("production", "add_transferprice", "change_transferprice")
            ),  # fmt: skip
            Action("delete", _("Delete prices"), _perms("production", "delete_transferprice")),
        ),
    ),
    Area(
        "reporting",
        _("Financial reports: balance sheet, P&L, «ОС», comparisons"),
        _perms("reporting", "view_reportline"),
        steps=(
            Action("lines", _("Report lines"), _perms("reporting", "add_reportline", "change_reportline")),
            Action(
                "balance", _("Type balance sheet figures and the «ОС» register"), _perms("reporting", "edit_balance")
            ),  # fmt: skip
            Action("load", _("Load the workbook «БАЛАНС», «Срав.таб», «Свод»"), _perms("reporting", "load_workbooks")),
            Action("close", _("Close and reopen a month"), _perms("reporting", "close_month")),
        ),
    ),
    Area(
        "excise",
        _("Excise: rates per litre and the month's excise"),
        _perms("production", "view_excisegroup", "view_exciserate"),
        steps=(
            Action(
                "change",
                _("Add and change groups and rates"),
                _perms("production", "add_excisegroup", "change_excisegroup", "add_exciserate", "change_exciserate"),
            ),
            Action("delete", _("Delete rates"), _perms("production", "delete_exciserate")),
        ),
    ),
    Area(
        "payroll",
        _("Salaries: the payroll, staff, departments, staff debts"),
        _perms("payroll", "view_payrollmonth", "view_employee"),
        steps=(
            Action(
                "load", _("Load the payroll workbook"), _perms("payroll", "add_payrollmonth", "change_payrollmonth")
            ),  # fmt: skip
            Action("debts", _("Enter loans and repayments"), _perms("payroll", "add_debtentry")),
            Action("delete_debts", _("Delete entered loans and repayments"), _perms("payroll", "delete_debtentry")),
        ),
    ),
    Area(
        "cash_plan",
        _("Weekly cash plan"),
        _perms("planning", "view_cashplan"),
        # Plans are drafts, so emptying a cell may delete it.
        _perms("planning", "add_cashplan", "change_cashplan", "delete_cashplan"),
    ),
    Area(
        "collections",
        _("Collections by region"),
        _perms("planning", "view_collectionplan"),
        _perms("planning", "add_collectionplan", "change_collectionplan", "delete_collectionplan"),
    ),
    # --- Handbooks -------------------------------------------------------------------------------------------------
    Area(
        "handbook",
        _("Handbook: articles and categories"),
        _perms("cashbook", "view_article", "view_category"),
        _perms("cashbook", "add_article", "change_article", "add_category", "change_category"),
        group="handbooks",
    ),
    Area(
        "counterparties",
        _("Counterparties and regions"),
        _perms("cashbook", "view_counterparty", "view_region", "view_company"),
        _perms(
            "cashbook",
            "add_counterparty",
            "change_counterparty",
            "add_region",
            "change_region",
            "add_company",
            "change_company",
        ),  # fmt: skip
        group="handbooks",
    ),
    Area(
        "rates",
        _("Exchange rates"),
        _perms("cashbook", "view_exchangerate"),
        _perms("cashbook", "add_exchangerate", "change_exchangerate"),
        group="handbooks",
    ),
    # --- Sales -----------------------------------------------------------------------------------------------------
    Area(
        "plan",
        _("Sales and production plan"),
        _perms("sales", "view_plan"),
        _perms("sales", "add_plan", "change_plan"),
        group="sales",
    ),
    Area(
        "shipments",
        _("Shipments to customers and the SmartUp sales report"),
        _perms("production", "view_productshipment"),
        _perms("production", "add_productshipment", "change_productshipment"),
        group="sales",
    ),
    # --- Production ------------------------------------------------------------------------------------------------
    Area(
        "recipes",
        _("Recipes and norms"),
        _perms("production", "view_recipeline"),
        # Editing a recipe removes lines; products and their other names are kept with recipes.
        # A product entered by mistake can be deleted; one with production, stock or shipments can't.
        _perms(
            "production",
            "add_recipeline",
            "change_recipeline",
            "delete_recipeline",
            "add_product",
            "change_product",
            "delete_product",
            "view_productalias",
            "add_productalias",
            "change_productalias",
        ),
        group="production",
    ),  # fmt: skip
    Area(
        "production",
        _("Daily production and calculation"),
        _perms("production", "view_productionrun"),
        _perms("production", "add_productionrun", "change_productionrun"),
        group="production",
    ),
    Area(
        "materials",
        _("Raw materials: receipts, goods in transit, write-offs, counts"),
        _perms("production", "view_material", "view_materialmove", "view_materialreceipt", "view_materialorder"),
        _perms(
            "production",
            "add_material",
            "change_material",
            "add_materialmove",
            "change_materialmove",
            "add_materialreceipt",
            "change_materialreceipt",
            "add_materialorder",
            "change_materialorder",
        ),
        group="production",
    ),  # fmt: skip
    Area(
        "goods",
        _("Finished goods and shipments"),
        _perms("production", "view_product", "view_productmove"),
        _perms("production", "add_productmove", "change_productmove"),
        group="production",
    ),
    Area(
        "service_tariffs",
        _("Service tariffs of bottling contractors"),
        _perms("production", "view_servicetariff"),
        _perms("production", "add_servicetariff", "change_servicetariff", "delete_servicetariff"),
        group="production",
    ),
    Area(
        "production_import",
        _("Production import from Excel"),
        edit=_perms("production", "import_excel"),
        group="production",
    ),  # fmt: skip
    Area("costs", _("Production cost and margin"), _perms("production", "view_costs"), group="production"),
    # No role has it as standard: the superuser gives it under Roles and permissions.
    Area(
        "batch_correction",
        _("Correcting a produced batch's materials"),
        edit=_perms("production", "correct_batch"),
        group="production",
    ),  # fmt: skip
    Area(
        "period_close",
        _("Closing a period (production records)"),
        _perms("production", "view_closedperiod"),
        _perms("production", "add_closedperiod"),
        group="production",
    ),
    # --- Purchases, administration ---------------------------------------------------------------------------------
    Area(
        "purchases",
        _("Purchases: vendors, bills and payments made"),
        _perms("purchases", "view_bill"),
        _perms("purchases", "add_bill", "change_bill"),
        group="purchases",
    ),
    Area(
        "users",
        _("Users, roles and permissions"),
        _perms("users", "view_user"),
        _perms("users", "add_user", "change_user"),
        editable=False,
        group="admin",
    ),
]
AREAS_BY_KEY = {area.key: area for area in AREAS}


# Each role's standard access: {section: level}; sections not listed have no access.
STANDARD_ACCESS: dict[str, dict[str, str]] = {
    Role.FINANCE: {
        "cash": EDIT, "handbook": EDIT, "counterparties": EDIT, "rates": EDIT, "cash_plan": EDIT,
        "collections": EDIT, "plan": EDIT, "shipments": EDIT, "settlements": EDIT, "purchases": EDIT,
        "recipes": VIEW, "production": VIEW, "materials": VIEW, "goods": VIEW, "costs": VIEW,
        "period_close": EDIT, "reporting": EDIT, "service_tariffs": EDIT, "transfer_prices": EDIT, "payroll": EDIT,
        "excise": EDIT,
    },
    # Production only: Выпуск за день, Журнал выпуска, Сырьё на складе, Поступления сырья,
    # Готовая продукция, Рецептуры и нормы, Движения склада.
    Role.PLANNER: {
        "recipes": EDIT, "production": EDIT, "materials": EDIT, "goods": EDIT, "shipments": EDIT,
        "period_close": VIEW, "service_tariffs": VIEW,
    },
    Role.TECHNOLOGIST: {
        "recipes": EDIT, "production": EDIT, "materials": EDIT, "goods": EDIT, "shipments": EDIT,
        "period_close": VIEW, "service_tariffs": VIEW,
    },
    Role.OPERATOR: {"shipments": EDIT, "settlements": VIEW},
    Role.MANAGER: {
        "cash": EDIT, "handbook": EDIT, "counterparties": EDIT, "rates": EDIT, "cash_plan": EDIT,
        "collections": EDIT, "plan": EDIT, "shipments": EDIT, "settlements": EDIT, "purchases": EDIT,
        "recipes": EDIT, "production": EDIT, "materials": EDIT, "goods": EDIT, "production_import": EDIT,
        "costs": VIEW, "period_close": EDIT, "reporting": EDIT, "service_tariffs": EDIT,
        "transfer_prices": EDIT, "payroll": EDIT, "excise": EDIT,
    },
}  # fmt: skip


def standard_actions(role: str, area: Area) -> frozenset[str]:
    return area.normalize(STANDARD_ACCESS[role].get(area.key, NONE))


def standard_level(role: str, area: Area) -> str:
    return area.level_of(standard_actions(role, area))


def changed_actions(role: str) -> dict[str, frozenset[str]]:
    """The superuser's changes to ``role``: {section key: actions}, for sections that still exist and may change. A
    change stored as a level (before sections had actions) reads as that level's actions."""
    from .models import RoleAccess

    found = {}
    for access in RoleAccess.objects.filter(role=role):
        area = AREAS_BY_KEY.get(access.area)
        if area is None or not area.editable:
            continue
        if access.actions is not None:
            found[area.key] = area.normalize(access.actions)
        elif access.level in area.levels:
            found[area.key] = area.actions_for(access.level)
    return found


def changed_levels(role: str) -> dict[str, str]:
    """The sections changed from the standard, each in one word (no access, views, works, partly)."""
    return {key: AREAS_BY_KEY[key].level_of(keys) for key, keys in changed_actions(role).items()}


def role_actions(role: str) -> dict[str, frozenset[str]]:
    """{section key: actions} the role has now: its standard access with the superuser's changes."""
    changed = changed_actions(role)
    return {area.key: changed.get(area.key, standard_actions(role, area)) for area in AREAS}


def role_levels(role: str) -> dict[str, str]:
    """{section key: the role's access in one word}."""
    return {key: AREAS_BY_KEY[key].level_of(keys) for key, keys in role_actions(role).items()}


def permissions_for(access: dict) -> set[str]:
    """Every permission of {section key: level or actions}."""
    return {perm for area in AREAS for perm in area.permissions(access.get(area.key, NONE))}


def access_matrix() -> list[dict]:
    """Rows of (section, access per role, whether it differs from the standard) for the Roles page, grouped by menu
    section: each cell has the role's level in one word and the actions it has of the section's."""
    current = {role: role_actions(role) for role in Role}
    groups = dict(GROUPS)
    rows = []
    for area in sorted(AREAS, key=lambda area: [key for key, _label in GROUPS].index(area.group)):
        cells = []
        for role in Role:
            keys = current[role][area.key]
            cells.append({
                "level": area.level_of(keys), "changed": keys != standard_actions(role, area),
                "count": len(keys), "total": len(area.actions),
                "actions": [action.label for action in area.actions if action.key in keys],
            })  # fmt: skip
        everything = [action.label for action in area.actions]
        rows.append({
            "label": area.label, "group": groups[area.group], "key": area.key,
            "cells": [*cells, {"level": EDIT, "changed": False, "count": len(everything), "total": len(everything),
                               "actions": everything}],  # the superuser
        })  # fmt: skip
    return rows


# --- Users and their role ---------------------------------------------------------------


def user_role(user) -> str:
    """The user's role value: SUPERUSER, a Role, or "" for none."""
    if user.is_superuser:
        return SUPERUSER
    names = {group.name for group in user.groups.all()}
    return next((role.value for role in Role if role.value in names), "")


def role_label(value: str) -> str:
    if value == SUPERUSER:
        return str(_("Superuser"))
    return str(Role(value).label) if value else str(_("No role"))


def set_role(user, value: str) -> None:
    """Give ``user`` exactly one role (or none); other, non-role groups are kept."""
    user.is_superuser = user.is_staff = value == SUPERUSER
    user.save(update_fields=["is_superuser", "is_staff"])
    user.groups.remove(*Group.objects.filter(name__in=Role.values))
    if value in Role.values:
        user.groups.add(Group.objects.get(name=value))


# --- Writing roles to the database ------------------------------------------------------


def _sync_group(role: str) -> list[str]:
    """Give the role's group exactly its current permissions. Returns permissions not found."""
    wanted = permissions_for(role_actions(role))
    query = Q(pk__in=[])
    for name in wanted:
        app_label, codename = name.split(".")
        query |= Q(content_type__app_label=app_label, codename=codename)
    permissions = list(Permission.objects.filter(query).select_related("content_type"))
    found = {f"{p.content_type.app_label}.{p.codename}" for p in permissions}
    group, _created = Group.objects.get_or_create(name=role)
    group.permissions.set(permissions)
    return sorted(wanted - found)


def sync_roles() -> list[str]:
    """Create the role groups and set their permissions exactly. Returns permissions not found."""
    missing = []
    for role in Role:
        missing += _sync_group(role.value)
    return missing


@transaction.atomic
def change_access(role: str, access: dict, user=None) -> list[tuple[Area, frozenset, frozenset]]:
    """Set ``role``'s access to the given sections — each a level or a set of actions; returns (section, old
    actions, new actions) for each change.

    Access equal to the standard is stored as no change at all, so the role follows the standard again; every
    change is logged.
    """
    from .models import RoleAccess, RoleAccessChange

    current = role_actions(role)
    changes = []
    for key, value in access.items():
        area = AREAS_BY_KEY.get(key)
        if area is None or not area.editable:
            continue
        if isinstance(value, str) and value not in area.levels:
            continue
        keys = area.normalize(value)
        old = current[key]
        if keys == old:
            continue
        if keys == standard_actions(role, area):
            RoleAccess.objects.filter(role=role, area=key).delete()
        else:
            RoleAccess.objects.update_or_create(role=role, area=key, defaults={
                "level": area.level_of(keys), "actions": sorted(keys), "changed_by": user,
            })  # fmt: skip
        RoleAccessChange.objects.create(
            role=role, area=key, old_level=area.level_of(old), new_level=area.level_of(keys),
            old_actions=sorted(old), new_actions=sorted(keys), changed_by=user,
        )  # fmt: skip
        changes.append((area, old, keys))
    if changes:
        _sync_group(role)
    return changes


def reset_access(role: str, user=None) -> list[tuple[Area, frozenset, frozenset]]:
    """Put ``role`` back to its standard access."""
    return change_access(role, {area.key: standard_actions(role, area) for area in AREAS if area.editable}, user)
