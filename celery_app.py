"""
Celery + Redis Distributed Task Queue Configuration.
Used when running horizontal multi-container web + worker deployments on AWS ECS / Cloud Run.
"""

from config import settings

try:
    from celery import Celery

    celery_app = Celery(
        "autonomous_ai_sdr",
        broker=settings.REDIS_URL,
        backend=settings.REDIS_URL,
        include=["worker_tasks"],
    )
    celery_app.conf.update(
        task_serializer="json",
        accept_content=["json"],
        result_serializer="json",
        timezone="UTC",
        enable_utc=True,
        task_acks_late=True,
        worker_prefetch_multiplier=1,
        beat_schedule={
            "process-due-sequences-every-minute": {
                "task": "worker_tasks.task_process_due_sequences",
                "schedule": 60.0,
            },
            "run-icp-discovery-every-5-minutes": {
                "task": "worker_tasks.task_run_icp_discovery",
                "schedule": 300.0,
            },
        },
    )
except ImportError:
    celery_app = None
