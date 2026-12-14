from pprint import pformat
import sys
from datetime import datetime
import io

from pydantic import BaseModel, Field
import subprocess
import os
import textwrap
from typing import Dict, Optional, Literal, List
import re
import htcondor
import logging

import requests
import asyncio

from natsprovider.utils import generate_uid, TokenManager
from natsprovider.condor import configuration as cfg

from enum import Enum


class JobStatus(Enum):
    unexpanded = 0
    idle = 1
    running = 2
    removed = 3
    completed = 4
    held = 5
    error = 6

    def __str__(self):
        return Enum.__str__(self).split(".")[1]


CONDOR_ATTEMPTS = 3

token_manager = TokenManager(
    iam_issuer=cfg.IAM_ISSUER,
    refresh_token=cfg.REFRESH_TOKEN,
    iam_client_id=cfg.IAM_CLIENT_ID,
    iam_client_secret=cfg.IAM_CLIENT_SECRET,
    token_validity_seconds=cfg.TOKEN_VALIDITY_SECONDS,
    bearer_token_path=cfg.BEARER_TOKEN_PATH,
)


class HTCondorException(IOError):
    pass


async def _shell(cmd: str):
    proc = await asyncio.create_subprocess_exec(
        "/bin/bash",
        "-c",
        cmd,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
    )
    stdout, stderr = await proc.communicate()

    if proc.returncode is None:
        raise subprocess.CalledProcessError(
            returncode=-1, cmd="/bin/bash", stderr="Process did not complete"
        )

    if proc.returncode > 0:
        logging.getLogger("CondorShell").error(str(stderr, "utf-8"))
        raise subprocess.CalledProcessError(
            returncode=proc.returncode, cmd="/bin/bash", stderr=str(stderr)
        )

    return str(stdout)


class CondorSubmit(BaseModel):
    job_name: Optional[str] = Field(
        default=None,
        description="JobBatchName representing an external job_id, used for job lookup with *_by_name methods",
    )

    executable: Optional[str] = Field(
        default="/bin/bash", description="Path to the executable"
    )

    log: str = Field(default="output.log", description="Log file")

    stdout: str = Field(default="stdout.txt", description="Standard output stream")

    stderr: str = Field(default="stderr.txt", description="Standard error stream")

    when_to_transfer_output: Literal["ON_EXIT", "ON_EXIT_OR_EVICT", "NEVER"] = Field(
        default="ON_EXIT", description="Define the policy for returning data file"
    )

    should_transfer_files: Literal["Yes", "No"] = Field(
        default="Yes", description="Enable transferring data files"
    )

    transfer_output_files: List[str] = Field(
        default=[],
        description="List of files to be downloaded at the end of the job (basename, without path)",
    )

    request_cpus: Optional[int] = Field(
        default=None, description="Total amount of CPU requested to run the job"
    )

    request_gpus: Optional[int] = Field(
        default=None, description="Total amount of GPU requested to run the job"
    )

    request_memory: Optional[int] = Field(
        default=None,
        description="Total amount of memory requested to run the job in MB",
    )

    routing_requirements: dict[str, str] = Field(
        default_factory=dict, description="Routing requirements for the Condor job"
    )

    @property
    def logger(self) -> logging.Logger:
        logger = logging.getLogger("CondorSubmit")
        logger.setLevel(logging.DEBUG if cfg.DEBUG else logging.INFO)
        return logger

    def submit_file(self, command: str, condor_dir: str):
        optional_field_keys = ["request_memory", "request_cpus", "request_gpus"]

        resource_requirements = "\n".join(
            [
                f"{k} = {getattr(self, k)}"
                for k in optional_field_keys
                if getattr(self, k) is not None
            ]
        )

        routing_requirements = (
            "requirements = "
            + (
                " && ".join(
                    [f'({k} == "{v}")' for k, v in self.routing_requirements.items()]
                )
            )
            if len(self.routing_requirements) > 0
            else ""
        )

        ret = textwrap.dedent(f"""
            scitokens_file = /dev/null
            +Owner = undefined
            +JobBatchName               = "{self.job_name}"
            
            executable                  = {self.executable}
            arguments                   = {os.path.basename(command)}
            log                         = {os.path.join(condor_dir, self.log)}
            error                       = {os.path.join(condor_dir, self.stderr)}
            output                      = {os.path.join(condor_dir, self.stdout)}
            
            %(resource_requirements)s
            %(routing_requirements)s
            
            when_to_transfer_output     = {self.when_to_transfer_output}
            should_transfer_files       = {self.should_transfer_files}
            transfer_input_files        = {os.path.abspath(command)}
            transfer_output_files       = {",".join(self.transfer_output_files)}
            
            queue
        """) % {
            "resource_requirements": resource_requirements,
            "routing_requirements": routing_requirements,
        }
        self.logger.debug("Generated submit file:\n%s", ret)
        return ret


class CondorConfiguration(BaseModel):
    pool: str = Field(
        description="Schedd central manager (e.g. ce01t-htc.cr.cnaf.infn.it:9619)",
    )

    scheduler_name: str = Field(
        description="Name of the scheduler (e.g. ce01t-htc.cr.cnaf.infn.it)",
    )

    verbose: bool = Field(
        default=False,
        description="If true, debug messages are printed.",
    )

    last_token_refresh: Optional[datetime] = Field(
        default=None,
        description="Internal field storing the last update of the authentication token",
    )

    @property
    def logger(self) -> logging.Logger:
        logger = logging.getLogger("CondorConfig")
        logger.setLevel(logging.DEBUG if cfg.DEBUG else logging.INFO)
        return logger

    @staticmethod
    def initialize_htcondor():
        os.environ["CONDOR_CONFIG"] = os.environ.get("CONDOR_CONFIG", "/dev/null")
        os.environ["_condor_SEC_CLIENT_AUTHENTICATION_METHODS"] = os.environ.get(
            "_condor_SEC_CLIENT_AUTHENTICATION_METHODS", "SCITOKENS"
        )

        os.environ["BEARER_TOKEN"] = token_manager.token

        htcondor.param["SEC_CLIENT_AUTHENTICATION_METHODS"] = "SCITOKENS"
        htcondor.reload_config()

        logger = logging.getLogger("CondorConfig")
        logger.info("HTCondor initialized")

    @staticmethod
    def _ensure_token():
        os.environ["BEARER_TOKEN"] = token_manager.token
        os.environ["SEC_TOKEN"] = token_manager.token

    async def get_schedd(self):
        self._ensure_token()
        if not hasattr(self, "_schedd"):
            collector = htcondor.Collector(self.pool)
            for attempt in range(CONDOR_ATTEMPTS + 1):
                try:
                    schedd_ad = collector.locate(
                        htcondor.DaemonTypes.Schedd, self.scheduler_name
                    )
                    setattr(self, "_schedd", htcondor.Schedd(schedd_ad))
                except htcondor.HTCondorIOError as e:
                    if attempt == CONDOR_ATTEMPTS:
                        raise e
                    await asyncio.sleep(0.1)
                    continue

        return self._schedd

    async def query(self, job_id: Optional[int] = None):
        for attempt in range(CONDOR_ATTEMPTS + 1):
            try:
                schedd = await self.get_schedd()
                ret = {int(j["ClusterId"]): j for j in schedd.query()}
                self.logger.debug(
                    "Queried %d jobs (after %d failures)", len(ret), attempt
                )
                if job_id is None:
                    return ret
                return ret[job_id]

            except htcondor.HTCondorIOError as e:
                if attempt == CONDOR_ATTEMPTS:
                    raise e
                await asyncio.sleep(0.1)
                continue

    async def query_by_name(self, job_name: str):
        self.logger.debug("Querying job by name: %s", job_name)
        for attempt in range(CONDOR_ATTEMPTS + 1):
            try:
                schedd = await self.get_schedd()
                ret = schedd.query(constraint=f'JobBatchName == "{job_name}"')
                if len(ret) == 0:
                    raise HTCondorException(f"Job {job_name} not found.")
                # if len(ret) > 1:
                #     raise HTCondorException(
                #         f"Ambiguous job name {job_name} selecting jobs "
                #         f"{', '.join([str(j['ClusterId']) for j in ret])}."
                #     )

                return ret[-1]

            except htcondor.HTCondorIOError as e:
                if attempt == CONDOR_ATTEMPTS:
                    raise e
                await asyncio.sleep(0.1)
                continue

    async def submit(self, job: str, submit: Optional[CondorSubmit] = None):
        uid = generate_uid()
        self.logger.debug(
            "Submitting to %s/%s job %s with UID %s",
            self.pool,
            self.scheduler_name,
            job,
            uid,
        )
        self._ensure_token()
        htcondor.param["COLLECTOR_HOST"] = self.pool
        if submit is None:
            submit = CondorSubmit()

        uid = generate_uid()
        submit.job_name = submit.job_name if submit.job_name is not None else uid
        condor_dir = f"/tmp/condor.{uid}"
        await _shell(f"mkdir -p {condor_dir}; chmod a+w {condor_dir}")
        submit_file_path = os.path.join(condor_dir, "condor.sub")
        script_file_path = os.path.join(condor_dir, "command.sh")

        with open(submit_file_path, "w") as submit_file:
            print(
                submit.submit_file(script_file_path, condor_dir=condor_dir),
                file=submit_file,
            )

        with open(script_file_path, "w") as script_file:
            print(job, file=script_file)

        ret = await _shell(
            f"cd {condor_dir}\n"
            + " ".join(
                [
                    "condor_submit",
                    f"-pool {self.pool}",
                    f"-name {self.scheduler_name}",
                    f"-spool {submit_file_path}",
                ]
            )
        )

        job_ids = [
            int(job_id)
            for job_id in ", ".join(
                re.findall(r"submitted to cluster ([\d, ]+).", ret)
            ).split(", ")
        ]

        if len(job_ids) > 0:
            return job_ids[0]

        self.logger.error(f"Failed to submit job {job}, condor output: \n{ret}")
        raise HTCondorException("Failed to submit job to cluster")

    async def status(self, job_id: int):
        jobs = await self.query()
        self.logger.debug(
            "Checking status for job with ID %s: \n%s",
            job_id,
            pformat(jobs),
        )
        return JobStatus(jobs[job_id]["JobStatus"])

    async def status_by_name(self, job_name: str):
        job = await self.query_by_name(job_name)
        self.logger.debug(
            "Checking status for job with name %s: \n%s",
            job_name,
            pformat(job),
        )
        return JobStatus(job["JobStatus"])

    async def retrieve_by_name(
        self, job_name: str, cleanup: bool = True
    ) -> Dict[str, str]:
        job = await self.query_by_name(job_name)
        files = await self._retrieve_job_output(job, cleanup=cleanup)
        if cleanup:
            self.logger.info("Cleaning up job %s with name %s", job, job_name)
            await self.delete_by_name(job_name)
        return files

    async def retrieve(self, job_id: int, cleanup: bool = True) -> Dict[str, str]:
        job = await self.query(job_id)
        files = await self._retrieve_job_output(job, cleanup=cleanup)
        if cleanup:
            self.logger.info("Cleaning up job %s with ID %s", job, job_id)
            await self.delete(job_id)
        return files

    async def _retrieve_job_output(self, job, cleanup: bool) -> Dict[str, str]:
        self._ensure_token()
        self.logger.info(
            "Retrieving job output for job %s into %s",
            job["ClusterId"],
            os.path.dirname(job["JobSubmitFile"]),
        )
        condor_dir = os.path.dirname(job["JobSubmitFile"])
        await _shell(f"mkdir -p {condor_dir}; chmod a+w {condor_dir}")
        for attempt in range(CONDOR_ATTEMPTS + 1):
            try:
                await _shell(
                    f"condor_transfer_data -pool {self.pool} -name {self.scheduler_name} {job['ClusterId']}"
                )
            except subprocess.CalledProcessError as e:
                if attempt == CONDOR_ATTEMPTS:
                    self.logger.error(
                        "Failed to transfer data for job %s after %d attempts",
                        job["ClusterId"],
                        attempt,
                    )
                    raise e
                else:
                    await asyncio.sleep(1)
                    continue
            else:
                break

        files = {
            f.split("=")[0]: open(f.split("=")[1]).read()
            for f in job["SUBMIT_TransferOutputRemaps"].split(";")
        }
        if self.verbose:
            for lfn, content in files.items():
                print(f"""=== {lfn} ===\n{content}\n=============""")

        if "TransferOutput" in job.keys():
            job_dir = job["SUBMIT_Iwd"]
            files.update(
                {
                    k: io.BytesIO(open(os.path.join(job_dir, k), "rb").read())
                    for k in job["TransferOutput"].split(",")
                }
            )

        if cleanup:
            await _shell(f"rm -rf {condor_dir}")

        return files

    async def delete(self, job_id: int):
        self._ensure_token()
        for attempt in range(CONDOR_ATTEMPTS + 1):
            try:
                return await _shell(
                    f"condor_rm -pool {self.pool} -name {self.scheduler_name} {job_id:d}"
                )
            except subprocess.CalledProcessError as e:
                if attempt == CONDOR_ATTEMPTS:
                    self.logger.error(
                        "Failed to delete job %d after %d attempts",
                        job_id,
                        attempt,
                    )
                    raise e
                else:
                    await asyncio.sleep(0.2)
                    continue

    async def delete_by_name(self, job_name: str):
        self._ensure_token()
        try:
            return await _shell(
                " ".join(
                    [
                        "condor_rm",
                        f"-pool {self.pool}",
                        f"-name {self.scheduler_name}",
                        f"""-constraint 'JobBatchName == "{job_name}"'""",
                    ]
                )
            )
        except subprocess.CalledProcessError as e:
            self.logger.error(
                "Failed to delete job with name %s",
                job_name,
            )
            raise e


CondorConfiguration.initialize_htcondor()
