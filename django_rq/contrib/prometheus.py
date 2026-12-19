from rq.job import JobStatus

from ..connection_utils import get_connection, get_connection_identity
from ..queues import get_queue
from ..workers import get_worker_class

try:
    from prometheus_client import Summary
    from prometheus_client.core import CounterMetricFamily, GaugeMetricFamily

    class RQCollector:
        """RQ stats collector"""

        summary = Summary('rq_request_processing_seconds_total', 'Time spent collecting RQ data')

        def collect(self):
            from ..settings import QUEUES

            with self.summary.time():
                rq_workers = GaugeMetricFamily('rq_workers', 'RQ workers', labels=['name', 'state', 'queues'])
                rq_job_successful_total = CounterMetricFamily(
                    'rq_job_successful_total', 'RQ successful job count', labels=['name', 'queues']
                )
                rq_job_failed_total = CounterMetricFamily(
                    'rq_job_failed_total', 'RQ failed job count', labels=['name', 'queues']
                )
                rq_working_seconds_total = CounterMetricFamily(
                    'rq_working_seconds_total', 'RQ total working time', labels=['name', 'queues']
                )

                rq_jobs = GaugeMetricFamily('rq_jobs', 'RQ jobs by status', labels=['queue', 'status'])

                worker_class = get_worker_class()
                # Keep clients alive so Python can't reuse an opaque pool's identity during the scrape.
                connection_by_identity = {}
                for queue_name in QUEUES:
                    connection = get_connection(queue_name)
                    identity = get_connection_identity(connection)
                    if identity not in connection_by_identity:
                        connection_by_identity[identity] = connection

                        for worker in worker_class.all(connection):
                            name = worker.name
                            label_queues = ','.join(worker.queue_names())
                            rq_workers.add_metric([name, worker.get_state(), label_queues], 1)
                            rq_job_successful_total.add_metric([name, label_queues], worker.successful_job_count)
                            rq_job_failed_total.add_metric([name, label_queues], worker.failed_job_count)
                            rq_working_seconds_total.add_metric([name, label_queues], worker.total_working_time)

                    queue = get_queue(queue_name, connection=connection)
                    rq_jobs.add_metric([queue_name, JobStatus.QUEUED.value], queue.count)
                    rq_jobs.add_metric([queue_name, JobStatus.STARTED.value], queue.started_job_registry.count)
                    rq_jobs.add_metric([queue_name, JobStatus.FINISHED.value], queue.finished_job_registry.count)
                    rq_jobs.add_metric([queue_name, JobStatus.FAILED.value], queue.failed_job_registry.count)
                    rq_jobs.add_metric([queue_name, JobStatus.DEFERRED.value], queue.deferred_job_registry.count)
                    rq_jobs.add_metric([queue_name, JobStatus.SCHEDULED.value], queue.scheduled_job_registry.count)

                yield rq_workers
                yield rq_job_successful_total
                yield rq_job_failed_total
                yield rq_working_seconds_total
                yield rq_jobs

except ImportError:
    RQCollector = None  # type: ignore[assignment, misc]
