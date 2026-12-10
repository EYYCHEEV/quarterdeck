from __future__ import annotations

import atexit
import importlib.util
import os
import shutil
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent


def _assemble(repository: Path) -> Path:
    deploy = repository / "deploy"
    spec = importlib.util.spec_from_file_location(
        "qd_server_lane", deploy / "server_lane.py"
    )
    if spec is None or spec.loader is None:
        raise ImportError("deploy/server_lane.py cannot be loaded")
    lane = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(deploy))
    try:
        spec.loader.exec_module(lane)
    finally:
        sys.path.remove(str(deploy))
    root = Path(tempfile.mkdtemp(prefix="qd-web-tests-"))
    atexit.register(shutil.rmtree, root, ignore_errors=True)
    lane.assemble_qd_web(root)
    return root


def _locate() -> tuple[Path, Path | None, Path | None]:
    lane_package = HERE.parent / "qd-web"
    if lane_package.is_dir():
        return lane_package, None, None
    if not (HERE.parent / "webapp.py").is_file():
        raise ImportError("qd-web tests need the lane tree or the repository")
    server = HERE.parents[1]
    repository = HERE.parents[3]
    root = _assemble(repository)
    package = root / "qd-web"
    sys.path[:0] = [str(package), str(HERE)]
    os.environ.setdefault("QD_SAMPLES", str(server / "api" / "chat-v2" / "samples"))
    os.environ.setdefault("QD_WEB", str(root))
    return package, server, repository


PKG, SERVER, REPOSITORY = _locate()
