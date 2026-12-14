from django.contrib import admin
from django.utils.translation import gettext_lazy as _

from myprofile.admin_filters import DateRangeFilter
from .models import EpayPayment


class TermsAcceptedFilter(admin.SimpleListFilter):
    """Платежи с согласием клиента с офертой и условиями возврата и без него
    (без — созданные до появления галочки на странице оплаты)."""
    title = _('Согласие с офертой')
    parameter_name = 'terms'

    def lookups(self, request, model_admin):
        return (('yes', _('Есть')), ('no', _('Нет')))

    def queryset(self, request, queryset):
        if self.value() == 'yes':
            return queryset.filter(terms_accepted_at__isnull=False)
        if self.value() == 'no':
            return queryset.filter(terms_accepted_at__isnull=True)
        return queryset


@admin.register(EpayPayment)
class EpayPaymentAdmin(admin.ModelAdmin):
    """Журнал онлайн-оплат — только чтение (источник правды — банк)."""
    list_display = ('invoice_id', 'provider', 'receipt_number', 'user', 'amount', 'status', 'bank_status',
                    'card_mask', 'terms_accepted', 'amount_mismatch', 'test_mode', 'created_at', 'paid_at')
    list_filter = ('provider', 'status', TermsAcceptedFilter, 'amount_mismatch', 'test_mode',
                   ('created_at', DateRangeFilter), ('paid_at', DateRangeFilter))
    date_hierarchy = 'created_at'
    ordering = ('-created_at',)
    search_fields = ('invoice_id', 'receipt_number', 'user__username', 'reference', 'bank_transaction_id')
    list_select_related = ('receipt', 'user')
    raw_id_fields = ('receipt', 'user')
    exclude = ('secret_hash',)
    readonly_fields = [f.name for f in EpayPayment._meta.fields if f.name != 'secret_hash']

    @admin.display(description=_('Согласие с офертой'), boolean=True, ordering='terms_accepted_at')
    def terms_accepted(self, obj):
        return obj.terms_accepted_at is not None

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
