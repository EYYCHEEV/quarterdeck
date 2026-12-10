from __future__ import annotations

import contextlib
import os
import pathlib
import re
import secrets
import socket
import subprocess
import time
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from . import sigv4

PIN_ENV: Final = "QD_MINIO_IMAGE_PIN"
FALLBACK_PIN_PATH: Final = pathlib.Path("/data/poweruser/tools/minio-image.pin")
PINNED_IMAGE: Final = re.compile(r"cgr\.dev/chainguard/minio@sha256:[0-9a-f]{64}")
LOOPBACK: Final = "127.0.0.1"
REGION: Final = "us-east-1"
VHOST_DOMAIN: Final = "s3.example.test"
DATA_DIR: Final = "/tmp/qd-media-store"
DOCKER_ENV_KEYS: Final = ("PATH", "HOME", "DOCKER_HOST", "DOCKER_CONFIG", "DOCKER_CONTEXT", "XDG_RUNTIME_DIR")


class MinioUnavailableError(RuntimeError):
    pass


def pin_path() -> pathlib.Path:
    named = os.environ.get(PIN_ENV)
    if named:
        return pathlib.Path(named)
    if FALLBACK_PIN_PATH.is_file():
        return FALLBACK_PIN_PATH
    raise MinioUnavailableError(f"set {PIN_ENV} to the MinIO image pin file")


def pinned_image() -> str:
    try:
        image = pin_path().read_text(encoding="utf-8").strip()
    except OSError as error:
        raise MinioUnavailableError("MinIO image pin file is missing") from error
    if PINNED_IMAGE.fullmatch(image) is None:
        raise MinioUnavailableError("MinIO image pin is not a Chainguard digest")
    return image


def docker(arguments: list[str], extra_env: Mapping[str, str] | None = None) -> str:
    env = {key: os.environ[key] for key in DOCKER_ENV_KEYS if key in os.environ}
    env.update(extra_env or {})
    try:
        done = subprocess.run(["docker", *arguments], env=env, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as error:
        raise MinioUnavailableError("docker is not usable") from error
    if done.returncode != 0:
        raise MinioUnavailableError(f"docker {arguments[0]} failed with exit code {done.returncode}")
    return done.stdout.strip()


def free_loopback_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((LOOPBACK, 0))
        port: int = probe.getsockname()[1]
        return port


@dataclass(frozen=True, slots=True)
class LocalMinio:
    container: str
    port: int
    credentials: sigv4.Credentials

    @classmethod
    def launch(cls) -> LocalMinio:
        image = pinned_image()
        docker(["image", "inspect", "--format", "{{.Id}}", image])
        credentials = sigv4.Credentials("qdtest" + secrets.token_hex(7), secrets.token_hex(20))
        minio = cls("qd-media-minio-" + secrets.token_hex(4), free_loopback_port(), credentials)
        settings = {
            "MINIO_ROOT_USER": credentials.access_key_id,
            "MINIO_ROOT_PASSWORD": credentials.secret_access_key,
            "MINIO_DOMAIN": VHOST_DOMAIN,
            "MINIO_UPDATE": "off",
            "MINIO_BROWSER": "off",
        }
        forwarded = [flag for name in settings for flag in ("-e", name)]
        publish = f"{LOOPBACK}:{minio.port}:9000"
        command = ["run", "-d", "--pull=never", "--name", minio.container, "-p", publish, *forwarded]
        try:
            docker([*command, image, "server", DATA_DIR, "--address", ":9000"], settings)
            minio.wait_ready()
        except BaseException:
            minio.remove()
            raise
        return minio

    @property
    def address(self) -> tuple[str, int]:
        return LOOPBACK, self.port

    def endpoint(self, *, path_style: bool = True) -> sigv4.Endpoint:
        host = LOOPBACK if path_style else VHOST_DOMAIN
        return sigv4.Endpoint("http", f"{host}:{self.port}", REGION, path_style=path_style)

    def client(self) -> sigv4.S3Client:
        return sigv4.S3Client(self.credentials, self.endpoint())

    def wait_ready(self, timeout_s: float = 30.0) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            with contextlib.suppress(OSError):
                if sigv4.send("GET", f"http://{LOOPBACK}:{self.port}/minio/health/live", timeout_s=1.0).status == 200:
                    return
            time.sleep(0.1)
        raise MinioUnavailableError("MinIO did not become ready")

    def stop(self) -> None:
        docker(["stop", "-t", "2", self.container])

    def resume(self) -> None:
        docker(["start", self.container])
        self.wait_ready()

    def remove(self) -> None:
        with contextlib.suppress(MinioUnavailableError):
            docker(["rm", "-f", "-v", self.container])

    def listed(self) -> bool:
        return bool(docker(["ps", "-a", "--filter", f"name=^{self.container}$", "--format", "{{.Names}}"]))
