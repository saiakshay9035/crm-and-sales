"""
Distributed Celery Tasks for the Autonomous AI SDR Platform:
- task_process_due_sequences: executes Day 0/3/7/12 cadence steps with jitter & rotation
- task_run_icp_discovery: runs autonomous lead discovery & verification
- task_sync_gmail_history: async Gmail push history.list sync
"""

import logging
from celery_app import celery_app

logger = logging.getLogger("worker_tasks")


def _task_decorator(name: str):
    if celery_app is not None:
        return celery_app.task(name=name, bind=True, max_retries=3, default_retry_delay=30)

    def _local_wrapper(fn):
        fn.delay = lambda *args, **kwargs: fn(None, *args, **kwargs)
        fn.apply_async = lambda args=(), kwargs={}: fn(None, *args, **kwargs)
        return fn

    return _local_wrapper


@_task_decorator("worker_tasks.task_process_due_sequences")
def task_process_due_sequences(self, max_batch: int = 10, apply_pacing_jitter: bool = True) -> dict:
    from sequence_scheduler import sequence_scheduler
    return sequence_scheduler.process_due_actions(
        max_batch=max_batch,
        apply_pacing_jitter=apply_pacing_jitter,
    )


@_task_decorator("worker_tasks.task_run_icp_discovery")
def task_run_icp_discovery(self, query: str = "B2B SaaS startup founder", limit: int = 5) -> dict:
    from scraper import StartupLeadScraper
    from database import add_lead
    leads = StartupLeadScraper().search_real_leads(query=query, limit=limit)
    saved = 0
    for lead in leads:
        if add_lead(lead):
            saved += 1
    return {"discovered": len(leads), "saved": saved}


@_task_decorator("worker_tasks.task_sync_gmail_history")
def task_sync_gmail_history(self, email_address: str, history_id: str, org_id: str = "org_default") -> dict:
    from google_oauth import sync_gmail_history
    return sync_gmail_history(email_address=email_address, history_id=history_id, org_id=org_id)
