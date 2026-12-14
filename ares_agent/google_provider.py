"""Google Cloud browser sign-in via gcloud Application Default Credentials."""

import asyncio
import os
import re
from pathlib import Path
from time import monotonic

from .security import register_secret

GOOGLE_PROTOCOLS = {"vertex-gemini", "vertex-chat"}
PROJECT = r"[a-z][a-z0-9-]{4,28}[a-z0-9]|[0-9]{6,20}"
LOCATION = r"global|[a-z]+(?:-[a-z0-9]+)+[0-9]"
SIGN_IN = "Connect Google with ares setup google or gcloud auth application-default login."


def endpoint(project, location, protocol):
    if not re.fullmatch(PROJECT, project) or not re.fullmatch(LOCATION, location):
        raise ValueError("Enter a Google Cloud project ID or number and a valid Vertex AI location.")
    if protocol not in GOOGLE_PROTOCOLS:
        raise ValueError("Choose a Google Vertex AI model API.")
    host = "aiplatform.googleapis.com" if location == "global" else f"{location}-aiplatform.googleapis.com"
    suffix = "publishers/google" if protocol == "vertex-gemini" else "endpoints/openapi"
    return f"https://{host}/v1/projects/{project}/locations/{location}/{suffix}"


def endpoint_project(url, protocol):
    parts = re.fullmatch(
        rf"https://[^/]+/v1/projects/({PROJECT})/locations/({LOCATION})/[^?]+",
        url,
    )
    if not parts or endpoint(*parts.groups(), protocol) != url:
        raise ValueError("Google sign-in can only send credentials to official Vertex AI endpoints.")
    return parts[1]


def validate_model(model, protocol):
    pattern = (
        r"gemini-[a-zA-Z0-9_.-]+" if protocol == "vertex-gemini"
        else r"[a-zA-Z0-9_-]+/[a-zA-Z0-9_.-]+"
    )
    if not re.fullmatch(pattern, model):
        example = "a Gemini model ID" if protocol == "vertex-gemini" else "a publisher/model ID"
        raise ValueError(f"Register {example} supported by your Vertex AI project.")


def gcloud():
    # Avoid the workspace as the binary search path on Windows.
    folders = [
        folder for folder in os.get_exec_path()
        if Path(folder).is_absolute() and Path(folder).resolve() != Path.cwd().resolve()
    ]
    name = "gcloud.cmd" if os.name == "nt" else "gcloud"
    for folder in folders:
        candidate = Path(folder) / name
        if candidate.is_file() and (os.name == "nt" or os.access(candidate, os.X_OK)):
            return str(candidate.resolve())
    raise ValueError("Install the Google Cloud CLI and add gcloud to PATH.")


async def login(*, no_browser=False):
    command = gcloud()
    args = ["auth", "application-default", "login"]
    if no_browser:
        args.append("--no-launch-browser")
    # The terminal must remain available for Google's one-time authorization flow.
    if await asyncio.to_thread(_interactive_login, command, args):
        raise ValueError("Google sign-in did not finish. Reopen provider setup to retry.")


def _interactive_login(command, args):
    import subprocess

    return subprocess.run([command, *args], cwd=Path(command).parent, check=False).returncode


class GoogleCredentials:
    """Short-lived access tokens stay in memory and are reused by parallel calls."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.value = ""
        self.until = 0.0

    async def token(self):
        async with self.lock:
            if self.value and monotonic() < self.until:
                return self.value
            command = gcloud()
            process = await asyncio.create_subprocess_exec(
                command, "auth", "application-default", "print-access-token", "--quiet",
                cwd=Path(command).parent,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                async with asyncio.timeout(30):
                    output, _ = await process.communicate()
            except TimeoutError:
                raise ValueError("Google credential check timed out. Verify the gcloud sign-in.") from None
            finally:
                if process.returncode is None:
                    process.kill()
                    await process.wait()
            value = output.decode("ascii", errors="ignore").strip()
            if process.returncode or not re.fullmatch(r"[A-Za-z0-9._~+/-]{16,8192}={0,2}", value):
                raise GoogleSignInRequired(SIGN_IN)
            self.value = register_secret(value)
            self.until = monotonic() + 120
            return self.value

    def invalidate(self):
        self.until = 0.0


class GoogleSignInRequired(ValueError):
    """Google Cloud CLI has no usable application credentials."""
