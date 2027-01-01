"""kubectl helpers for talking to an ESPresense-companion deployment.

Use this when the companion runs inside a Kubernetes cluster (which is the
typical deployment shape for ESPresense-companion). The functions here
shell out to `kubectl` — no in-process kube SDK dependency.

All operations target a deployment by name in a namespace and operate on a
specific container, with sane defaults for the upstream chart.
"""

from __future__ import annotations

import re
import shutil
import subprocess  # nosec: B404
from dataclasses import dataclass
from typing import Optional


# Safe pattern for Kubernetes resource names and file paths: alphanumeric,
# slashes, dots, hyphens, underscores.  Rejects shell metacharacters and
# null bytes that could be exploited in argument injection.
_VALID_PATH_RE = re.compile(r"^[\w./-]+\Z")

# Safe pattern for a kubectl --timeout value: digits followed by an optional
# time-unit suffix (s, m, h).  Rejects shell metacharacters, newlines, null
# bytes, and any characters that could inject additional kubectl flags.
_VALID_TIMEOUT_RE = re.compile(r"^\d+[smh]?\Z")

# Safe pattern for a kubectl --since value: a Go duration (5m, 1h) or an
# RFC3339 timestamp (2026-01-01T00:00:00Z).  Both start with a digit and
# contain only alphanumerics plus date/time punctuation — never spaces,
# dashes-led tokens, or shell metacharacters, so the value cannot smuggle
# additional kubectl flags.
_VALID_SINCE_RE = re.compile(r"^\d[\w:.+-]*\Z")


def _check_path(label: str, value: str) -> str:
    if not _VALID_PATH_RE.match(value):
        raise ValueError(
            f"{label} contains unsafe characters (got {value!r}). "
            "Only alphanumeric characters, dots, hyphens, underscores, "
            "and forward slashes are permitted."
        )
    return value


def _check_timeout(label: str, value: str) -> str:
    """Validate a kubectl --timeout value (e.g. ``120s``, ``5m``, ``1h``).

    Only digits followed by an optional single time-unit suffix are
    permitted.  This prevents argument injection via newlines, additional
    flags, or shell metacharacters.
    """
    if not _VALID_TIMEOUT_RE.match(value):
        raise ValueError(
            f"{label} contains unsafe characters (got {value!r}). "
            "Only a positive integer with an optional time-unit suffix "
            "(s, m, h) is permitted, e.g. '120s' or '5m'."
        )
    return value


@dataclass(frozen=True)
class K8sTarget:
    namespace: str = "espresense"
    deployment: str = "espresense-companion"
    container: str = "espresense-companion"
    config_path: str = "/config/espresense/config.yaml"

    def __post_init__(self) -> None:
        # Validate all user-supplied fields at construction time so every
        # method is guaranteed to receive safe values.
        object.__setattr__(
            self,
            "namespace",
            _check_path("namespace", self.namespace),
        )
        object.__setattr__(
            self,
            "deployment",
            _check_path("deployment", self.deployment),
        )
        object.__setattr__(
            self,
            "container",
            _check_path("container", self.container),
        )
        object.__setattr__(
            self,
            "config_path",
            _check_path("config_path", self.config_path),
        )


def _kubectl() -> str:
    path = shutil.which("kubectl")
    if not path:
        raise RuntimeError(
            "kubectl not found on PATH. Install kubectl or set "
            "the CLI to talk to the companion's HTTP API directly "
            "(but config writes need filesystem access)."
        )
    return path


def _run(
    args: list[str],
    *,
    stdin: Optional[bytes] = None,
    check: bool = True,
    text: bool = True,
) -> subprocess.CompletedProcess:
    """Run a kubectl command. Raises if it fails (when check=True)."""
    kc = _kubectl()
    proc = subprocess.run(  # nosec: B603
        [kc, *args],
        input=stdin,
        capture_output=True,
        text=text,
        check=False,
    )
    if check and proc.returncode != 0:
        stderr = (proc.stderr or "").strip()
        raise RuntimeError(f"kubectl {' '.join(args)} failed (exit {proc.returncode}): {stderr}")
    return proc


def pod_name(target: K8sTarget) -> str:
    """Resolve the running pod for the deployment."""
    proc = _run(
        [
            "-n",
            target.namespace,
            "get",
            "pods",
            "-l",
            f"app={target.deployment}",
            "-o",
            "jsonpath={.items[0].metadata.name}",
        ]
    )
    name = (proc.stdout or "").strip()
    if not name:
        # fall back: deploy/<name> targeting
        return ""
    return name


def exec_(
    target: K8sTarget, argv: list[str], *, stdin: Optional[str] = None, check: bool = True
) -> subprocess.CompletedProcess:
    """Run a command inside the companion container."""
    args = [
        "-n",
        target.namespace,
        "exec",
        f"deploy/{target.deployment}",
        "-c",
        target.container,
    ]
    if stdin is not None:
        args.append("-i")
    args.append("--")
    args.extend(argv)
    payload = stdin.encode("utf-8") if stdin is not None else None
    return _run(args, stdin=payload, check=check, text=False)


def read_config(target: K8sTarget) -> str:
    """Read the companion's YAML config file out of the running pod."""
    proc = exec_(target, ["cat", target.config_path], check=True)
    return proc.stdout.decode("utf-8")


def write_config(target: K8sTarget, yaml_text: str, *, backup: bool = True) -> None:
    """Replace the companion's YAML config file inside the running pod.

    When backup=True, a timestamped copy of the existing file is left at
    <path>.<unix-ts>.bak before the overwrite, so the change is reversible.
    """
    # Generate the timestamp inside the pod so the backup file reflects the
    # pod's clock, not the host's.
    ts_proc = exec_(target, ["date", "+%s"], check=True)
    ts = int(ts_proc.stdout.decode("utf-8").strip())
    bak_path = f"{target.config_path}.{ts}.bak"
    if backup:
        exec_(
            target,
            [
                "cp",
                target.config_path,
                bak_path,
            ],
            check=False,
        )
    # tee-by-stdin pattern: feed the file content as stdin, write with `dd`
    # so newlines and trailing whitespace are preserved verbatim.
    exec_(
        target,
        [
            "dd",
            f"of={target.config_path}",
        ],
        stdin=yaml_text,
        check=True,
    )


def logs(
    target: K8sTarget,
    *,
    tail: Optional[int] = None,
    since: Optional[str] = None,
    previous: bool = False,
    container: Optional[str] = None,
) -> str:
    """Fetch recent logs of the companion deployment (`kubectl logs`).

    The read-side sibling of `restart`: when the companion is unreachable,
    crash looping, or not picking up nodes/MQTT, this is what to look at.
    Targets the deployment by name (kubectl resolves it to one pod); on a
    crash loop, `previous=True` reads the logs of the container instance
    that died instead of the fresh (empty) one.

    Values are validated before they reach kubectl so none of them can
    smuggle additional flags into the argv (`tail` is an int; `since` must
    start with a digit and contain only date/time punctuation).
    """
    args = [
        "-n",
        target.namespace,
        "logs",
        f"deployment/{target.deployment}",
        "-c",
        container or target.container,
    ]
    if tail is not None:
        if tail < 1:
            raise ValueError("--tail must be >= 1 (pass None for the whole log)")
        args.append(f"--tail={tail}")
    if since is not None:
        cleaned = since.strip()
        if not cleaned:
            raise ValueError("--since must not be empty")
        if not _VALID_SINCE_RE.match(cleaned):
            raise ValueError(
                f"since contains unsafe characters (got {since!r}). "
                "Pass a Go duration (5m, 1h) or an RFC3339 timestamp, "
                "e.g. '2026-01-01T00:00:00Z'."
            )
        args.append(f"--since={cleaned}")
    if previous:
        args.append("--previous")
    proc = _run(args, check=True)
    return proc.stdout or ""


def restart(target: K8sTarget) -> None:
    """Trigger a rolling restart of the companion deployment."""
    _run(
        [
            "-n",
            target.namespace,
            "rollout",
            "restart",
            f"deployment/{target.deployment}",
        ],
        check=True,
    )


def rollout_status(target: K8sTarget, timeout: str = "120s") -> str:
    # Validate the user-supplied timeout before it reaches kubectl so a
    # malicious value cannot inject additional flags or arguments.
    _check_timeout("timeout", timeout)
    proc = _run(
        [
            "-n",
            target.namespace,
            "rollout",
            "status",
            f"deployment/{target.deployment}",
            f"--timeout={timeout}",
        ],
        check=False,
    )
    return (proc.stdout or "") + (proc.stderr or "")
