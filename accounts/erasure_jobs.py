"""Purge expired erasure case files independently of the operator's machine."""

from community_base.jobs import schedule
from community_base.jobs.registry import JobContext, JobPayload, register_handler

from accounts.models import ErasureDownload
from accounts.services.erasure_download import expire_files

HANDLER = "accounts.expire-erasure-downloads"


@register_handler(HANDLER)
def expire_erasure_downloads(context: JobContext, payload: JobPayload) -> None:
    del context, payload
    expire_files(ErasureDownload.objects.all())


schedule(HANDLER, cron="* * * * *", payload={}, name=HANDLER)
