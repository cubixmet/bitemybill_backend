from celery import shared_task


@shared_task
def handle_event(pk):
    from apps.whatsapp.webhooks import handle

    return handle(pk)


@shared_task
def sweep_events():
    from apps.whatsapp.webhooks import sweep

    return sweep()
