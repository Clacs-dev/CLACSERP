"""Corre uma vez as tarefas automáticas (alertas, cópia diária, avisos). Para um cron, com SCHEDULER_ENABLED=false.

Uso: python -m scripts.run_jobs
"""

from app.core.database import SessionLocal, engine
from app.services import scheduler

if __name__ == "__main__":
    scheduler.run_jobs(SessionLocal, engine)
