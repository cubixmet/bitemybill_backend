from celery import shared_task


@shared_task
def daily_alerts():
    from apps.notifications.daily import check_all

    return check_all()


@shared_task
def check_prints():
    from apps.printing.services import give_up_on_old

    return give_up_on_old()


@shared_task
def push_waiting_alerts():
    from apps.notifications.push import deliver_waiting

    return deliver_waiting()
