from celery import shared_task

from apps.billing.charging import charge_everyone


@shared_task
def daily_charges():
    """Safe to repeat: a day is noted once and a month is billed once."""
    return charge_everyone()
