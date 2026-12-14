from . import CondorConfiguration, CondorSubmit, CondorJobStatus
from .CondorConfiguration import HTCondorException
from .. import interlink
from ..utils import compute_pod_resource, JobStatus, Resources
from ..BaseNatsProvider import BaseNatsProvider
from ..apptainer_cmd_builder import BuildConfig
from textwrap import dedent

CondorConfiguration.initialize_htcondor()


class CondorProvider(BaseNatsProvider):
    def __init__(self, build_config: BuildConfig, **kwargs):
        BaseNatsProvider.__init__(self, build_config=build_config, **kwargs)
        self.condor = CondorConfiguration(
            pool=build_config.condor.pool,
            scheduler_name=build_config.condor.scheduler,
        )
        with open("/tmp/condor.env", "w") as f:
            print(
                dedent(f"""
                export _CONDOR_COLLECTOR_HOST={build_config.condor.pool}
                export _CONDOR_SCHEDULER_HOST={build_config.condor.scheduler}
            """),
                file=f,
            )

    async def create_pod(
        self, job_name: str, job_sh: str, pod: interlink.PodRequest
    ) -> str:
        """
        Submit the job to condor CE
        """
        request_cpus = compute_pod_resource(
            pod, resource="cpu", default_per_container="1"
        )
        request_memory = compute_pod_resource(
            pod, resource="memory", default_per_container="128"
        )
        request_gpu = compute_pod_resource(
            pod, resource="nvidia.com/gpu", default_per_container="0"
        )
        condor_options = CondorSubmit(
            job_name=job_name,
            executable=self.build_config.condor.shell_executable,
            transfer_output_files=["logs"],
            request_cpus=request_cpus,
            request_memory=request_memory,
            request_gpus=request_gpu if (request_gpu and request_gpu > 0) else None,
            routing_requirements=self.build_config.condor.routing_requirements,
        )
        await self.condor.submit(job_sh, condor_options)

        return job_name

    async def delete_pod(self, job_name: str) -> None:
        await self.condor.delete_by_name(job_name)

    async def get_pod_status_and_logs(self, job_name: str) -> JobStatus:
        try:
            status = await self.condor.status_by_name(job_name)
        except HTCondorException:
            return JobStatus(phase="unknown")

        if status == CondorJobStatus.held:
            return JobStatus(phase="pending", reason="Held")
        elif status == CondorJobStatus.idle:
            return JobStatus(phase="pending", reason="Pending")
        elif status == CondorJobStatus.running:
            return JobStatus(phase="running")
        elif status == CondorJobStatus.completed:
            output_struct = await self.condor.retrieve_by_name(job_name, cleanup=False)
            return JobStatus(
                phase="succeeded",
                logs_tarball=output_struct["logs"].read(),
            )

        return JobStatus(phase="unknown")
