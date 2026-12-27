from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess

from airflow import DAG
from airflow.operators.python import PythonOperator
from airflow.exceptions import AirflowSkipException

ROOT = Path("/service")


def launch(cause):
    command = ["/opt/venv/bin/python", "-m", "src.retrain", cause]
    if cause != "schedule":
        if not any((ROOT / "artifacts/retraining/inbox" / cause).glob("*.json")):
            raise AirflowSkipException("No events")
        command.append("--consume")
    subprocess.run(command, cwd=ROOT, check=True)


def workflow(cause):
    with DAG(dag_id=f"credit_retrain_{cause}", catchup=False, max_active_runs=1,
             start_date=datetime(2025, 1, 1, tzinfo=timezone.utc),
             schedule="@daily" if cause == "schedule" else "*/5 * * * *",
             tags=["credit", cause]) as dag:
        PythonOperator(task_id="evaluate_candidate", python_callable=launch,
                       op_kwargs={"cause": cause}, retries=2, retry_delay=timedelta(minutes=2))
    return dag


scheduled = workflow("schedule")
new_data = workflow("data")
drift_signal = workflow("drift")
