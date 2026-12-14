"""Mission-owned, bounded dev servers inside private Docker snapshots.

No host ports, host execution, or background work beyond the mission's lifetime.
The image must contain GNU timeout for an independent five-minute lifetime limit.
"""

import asyncio
import re
import shutil
import time
from uuid import uuid4

from .security import clean
from .verification import process, sandbox


class SandboxProcesses:
    def __init__(self, store, cfg, pid, root):
        self.store, self.cfg, self.pid, self.root = store, cfg, pid, root
        self.jobs = {}

    def save(self, handle, **fields):
        self.store.mutate(self.pid, "process.updated", "TOOLS", handle,
                          lambda s: s.setdefault("processes", {}).setdefault(handle, {}).update(fields),
                          export=False)

    async def recover(self):
        """Reap only persisted Ares-owned containers from an interrupted worker."""
        rows = self.store.get(self.pid)[0].get("processes", {})
        for handle, row in rows.items():
            if row.get("status") not in {"starting", "running", "cleanup_required"}:
                continue
            name = row.get("container", "")
            docker = shutil.which("docker")
            if not docker or not re.fullmatch(r"ares-[0-9a-f]{32}", name):
                self.save(handle, status="cleanup_required", error="Docker unavailable; inspect the saved container before restarting it.")
                continue
            try:
                code, out = await process([docker, "rm", "-f", name], self.root, 10)
                missing = "no such container" in out.lower()
                self.save(handle, status="interrupted" if code == 0 or missing else "cleanup_required",
                          error=out[-1000:] if code and not missing else "Worker restarted; run the saved command again if needed.")
            except (OSError, TimeoutError) as exc:
                self.save(handle, status="cleanup_required", error=clean(str(exc))[:1000])

    async def start(self, argv):
        self.validate(argv)
        if sum(not job["task"].done() for job in self.jobs.values()) >= 2:
            raise ValueError("Two sandbox processes are already running; stop one first")
        if len(self.jobs) >= 6:
            raise ValueError("Six process starts reached for this run; inspect existing process evidence")
        handle = "P-" + uuid4().hex
        name = "ares-" + uuid4().hex
        job = {"container": name, "output": "", "status": "starting"}
        self.save(handle, argv=argv, container=name, status="starting", started=time.time(),
                  lifetime_seconds=300, output="")
        self.jobs[handle] = job

        def output(body):
            job.update(output=body, status="running")

        async def run():
            try:
                changes = self.store.get(self.pid)[0]["changes"]
                code, body = await sandbox(
                    self.root, changes, self.cfg.sandbox_image,
                    ["timeout", "--signal=TERM", "--kill-after=5s", "300s", *argv],
                    writable=True, name=name, timeout=315, on_output=output,
                )
                job.update(status="completed" if code == 0 else "failed", exit_code=code, output=body)
            except asyncio.CancelledError:
                job.update(status="cancelled")
                raise
            except Exception as exc:
                job.update(status="failed", output=clean(str(exc))[:4000])
            finally:
                self.save(handle, **{k: v for k, v in job.items() if k != "task"})

        job["task"] = asyncio.create_task(run(), name=handle)
        await asyncio.sleep(0)
        return {"handle": handle, "status": job["status"], "lifetime_seconds": 300,
                "scope": "Private snapshot. Use process.exec to probe container localhost; no host ports are exposed."}

    @staticmethod
    def validate(argv):
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) and 0 < len(a) < 4096 and "\x00" not in a for a in argv):
            raise ValueError("Provide a nonempty argv array")

    def job(self, handle):
        if handle not in self.jobs:
            raise ValueError("No process with this handle in the active mission; use /trace for previous runs")
        return self.jobs[handle]

    async def poll(self, handle):
        job = self.job(handle)
        values = {k: v for k, v in job.items() if k not in {"task", "container"}}
        self.save(handle, **values)
        return values

    async def execute(self, handle, argv):
        self.validate(argv)
        job = self.job(handle)
        if job["task"].done():
            raise ValueError("Process exited; inspect process.poll output")
        docker = shutil.which("docker")
        if not docker:
            raise ValueError("Docker is unavailable")
        code, out = await process([docker, "exec", job["container"], *argv], self.root, 40)
        return f"Exit {code}\n{out}"

    async def stop(self, handle):
        job = self.job(handle)
        if not job["task"].done():
            job["task"].cancel()
        await asyncio.gather(job["task"], return_exceptions=True)
        return await self.poll(handle)

    async def close(self):
        await asyncio.gather(*(self.stop(handle) for handle in self.jobs))
