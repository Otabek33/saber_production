from django.contrib import admin

from .models import (
    LandedRule,
    Material,
    MaterialMove,
    Product,
    ProductAlias,
    ProductionRun,
    ProductMove,
    ProductPurchase,
    RecipeLine,
    ServiceTariff,
    TransferPrice,
)


@admin.register(Material)
class MaterialAdmin(admin.ModelAdmin):
    list_display = ["name", "unit", "kind", "shelf_life", "min_stock", "is_active"]
    list_filter = ["kind", "is_active"]
    search_fields = ["name"]


class RecipeLineInline(admin.TabularInline):
    model = RecipeLine
    extra = 0
    autocomplete_fields = ["material"]


class ProductAliasInline(admin.TabularInline):
    model = ProductAlias
    extra = 0


@admin.register(Product)
class ProductAdmin(admin.ModelAdmin):
    list_display = ["name", "sales_name", "volume", "position", "is_active"]
    list_editable = ["position", "is_active"]
    search_fields = ["name", "sales_name", "aliases__name"]
    inlines = [ProductAliasInline, RecipeLineInline]


@admin.register(ProductionRun)
class ProductionRunAdmin(admin.ModelAdmin):
    list_display = ["date", "product", "quantity", "contractor", "affects_stock", "status"]
    list_filter = ["product", "status"]
    date_hierarchy = "date"

    def has_delete_permission(self, request, obj=None):
        return False  # cancel instead, so the history stays


class MoveAdmin(admin.ModelAdmin):
    list_display = ["date", "kind", "quantity", "note", "is_cancelled"]
    list_filter = ["kind", "is_cancelled"]
    date_hierarchy = "date"
    readonly_fields = ["run", "source", "created_by", "created_at"]

    def has_delete_permission(self, request, obj=None):
        return False


@admin.register(MaterialMove)
class MaterialMoveAdmin(MoveAdmin):
    list_display = ["date", "material", *MoveAdmin.list_display[1:]]
    search_fields = ["material__name", "note"]


@admin.register(ProductMove)
class ProductMoveAdmin(MoveAdmin):
    list_display = ["date", "product", *MoveAdmin.list_display[1:]]
    search_fields = ["product__name", "note"]


@admin.register(LandedRule)
class LandedRuleAdmin(admin.ModelAdmin):
    """A landed cost counted from a «Оборот» line each month (import transport, certificates)."""

    list_display = ["kind", "line", "basis", "is_active"]
    list_filter = ["is_active"]


@admin.register(ServiceTariff)
class ServiceTariffAdmin(admin.ModelAdmin):
    """A contractor's price per unit for bottling or marking (Production › Service tariffs)."""

    list_display = ["contractor", "service", "price", "currency", "vat_rate", "valid_from"]
    list_filter = ["contractor", "service"]
    raw_id_fields = ["created_by"]


@admin.register(TransferPrice)
class TransferPriceAdmin(admin.ModelAdmin):
    """A group distributor's price per unit (Sales › Transfer prices)."""

    list_display = ["company", "product", "price", "valid_from"]
    list_filter = ["company"]
    raw_id_fields = ["created_by"]


@admin.register(ProductPurchase)
class ProductPurchaseAdmin(admin.ModelAdmin):
    """Goods bought for resale (Production › Bought goods)."""

    list_display = ["date", "supplier", "product", "quantity", "amount", "is_cancelled"]
    list_filter = ["product", "is_cancelled"]
    raw_id_fields = ["supplier", "created_by"]

    def has_delete_permission(self, request, obj=None):
        return False  # cancel instead, so the history stays
