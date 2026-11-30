from decimal import Decimal
from django.db import transaction as db_transaction
from django.db.models import Sum
from django.db.models.signals import post_delete, post_save, pre_save
from django.dispatch import receiver
from accounts.models import UserProfile
from .models import DeliveredOrder, PendingOrder, Transaction

_DATE_FIELD = DeliveredOrder._meta.get_field('date')
AUTO_DESCRIPTION = 'Order Delivered'


@receiver(post_save, sender=PendingOrder)
def handle_pending_order_status(sender, instance, **kwargs):
    if instance.status != 'Delivered':
        return
    with db_transaction.atomic():
        DeliveredOrder.objects.create(
            user_profile=instance.user_profile,
            name=instance.name,
            tracking=instance.tracking,
            model=instance.model,
            pin=instance.pin,
        )
        instance.delete()


def _sync_auto_credit(profile_id, date):
    with db_transaction.atomic():
        if not list(UserProfile.objects.select_for_update().filter(pk=profile_id).only('pk')):
            return

        total = DeliveredOrder.objects.filter(
            user_profile_id=profile_id, date=date,
        ).aggregate(total=Sum('return_amount'))['total'] or Decimal('0')

        autos = list(
            Transaction.objects.filter(
                user_profile_id=profile_id,
                date=date,
                transaction_type='credit',
                auto_created=True,
            ).order_by('id')
        )

        if total <= 0:
            for txn in autos:
                txn.delete()
            return

        if not autos:
            Transaction.objects.create(
                user_profile_id=profile_id,
                date=date,
                transaction_type='credit',
                description=AUTO_DESCRIPTION,
                amount=total,
                auto_created=True,
            )
            return

        keep, *extra = autos
        if keep.amount != total or keep.description != AUTO_DESCRIPTION:
            keep.amount = total
            keep.description = AUTO_DESCRIPTION
            keep.save()
        for txn in extra:
            txn.delete()


@receiver(pre_save, sender=DeliveredOrder)
def remember_old_delivery_key(sender, instance, **kwargs):
    instance._old_key = None
    if instance.pk:
        instance._old_key = (
            DeliveredOrder.objects.filter(pk=instance.pk)
            .values_list('user_profile_id', 'date')
            .first()
        )


@receiver([post_save, post_delete], sender=DeliveredOrder)
def update_transaction(sender, instance, **kwargs):
    keys = {(instance.user_profile_id, _DATE_FIELD.to_python(instance.date))}
    old_key = instance.__dict__.pop('_old_key', None)
    if old_key:
        keys.add((old_key[0], _DATE_FIELD.to_python(old_key[1])))
    for profile_id, date in sorted(keys):
        _sync_auto_credit(profile_id, date)


@receiver(pre_save, sender=Transaction)
def store_old_user_profile(sender, instance, **kwargs):
    instance._old_user_profile_id = None
    if instance.pk:
        instance._old_user_profile_id = (
            Transaction.objects.filter(pk=instance.pk)
            .values_list('user_profile_id', flat=True)
            .first()
        )


def _recalc_amount_due(profile_id):
    if not profile_id:
        return
    totals = {
        row['transaction_type']: row['total']
        for row in Transaction.objects.filter(user_profile_id=profile_id)
        .values('transaction_type')
        .annotate(total=Sum('amount'))
    }
    amount_due = totals.get('credit', Decimal('0')) - totals.get('debit', Decimal('0'))
    UserProfile.objects.filter(pk=profile_id).update(amount_due=amount_due)  # no-op if profile was cascade-deleted


@receiver([post_save, post_delete], sender=Transaction)
def update_amount_due(sender, instance, **kwargs):
    _recalc_amount_due(instance.user_profile_id)
    old_id = getattr(instance, '_old_user_profile_id', None)
    if old_id and old_id != instance.user_profile_id:
        _recalc_amount_due(old_id)