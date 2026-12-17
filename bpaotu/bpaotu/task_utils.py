from bpaotu.celery import app

from celery import current_task
from celery.exceptions import Ignore

import datetime
import json
import numpy as np

class NumpyEncoder(json.JSONEncoder):
    """ Special json encoder for numpy types """
    def default(self, obj):
        if isinstance(obj, np.integer):
            return int(obj)
        elif isinstance(obj, np.floating):
            return float(obj)
        elif isinstance(obj, np.ndarray):
            return obj.tolist()
        elif isinstance(obj, (datetime.date, datetime.datetime)):
            return obj.isoformat()
        return json.JSONEncoder.default(self, obj)

def stop_if_superseded(submission):
    """
    End the current task, and the rest of its chain, if its run was cancelled or replaced by a newer one.
    submission.run_id is the id of the task that started the latest run. Celery passes that id on as the
    root_id of every task started from it. Does nothing outside a worker, or if no run_id was recorded.
    """
    root_id = current_task.request.root_id if current_task else None
    run_id = submission.run_id
    if root_id and run_id and root_id != run_id:
        raise Ignore('Run was cancelled or replaced by a newer one')

def find_task_id_for_submission(submission_id):
    inspector = app.control.inspect()
    active_tasks = inspector.active()
    
    if not active_tasks:
        return None

    for tasks in active_tasks.values():
        for task in tasks:
            if submission_id in task.get('args', []):
                return task.get('id')
    return None
