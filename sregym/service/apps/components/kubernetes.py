"""Checked Kubernetes command transport for manifest-based applications."""

import subprocess

import yaml


def _captured(stream) -> str:
    if isinstance(stream, bytes):
        stream = stream.decode("utf-8", errors="replace")
    return (stream or "").strip()


class KubernetesCommandFailed(subprocess.CalledProcessError):
    """A failed kubectl command that reads as its command, exit status and captured output.

    ``command`` captures both streams but ``CalledProcessError`` names only the
    command and the exit status, so every recorder that keeps ``str(error)`` --
    the injectors, the oracles and the conductor's cleanup log -- threw away the
    one line that said why kubectl refused. An injector that died inside a client
    script left "returned non-zero exit status 1" as the only account of itself
    anywhere, and its cause was unrecoverable.

    Applications and oracles across the suite catch ``subprocess.CalledProcessError``
    to decide that a resource was missing and to classify failures, so this stays
    one of those; only the message grows. Same shape as ``KubectlError`` in
    ``sregym/conductor/oracles/application_recovery.py``.
    """

    def __str__(self) -> str:
        stderr = _captured(self.stderr)[-1000:]
        stdout = _captured(self.stdout)[-1000:]
        detail = f"stderr: {stderr}" if stderr else f"stdout: {stdout}" if stdout else "no output captured"
        return f"{super().__str__()} {detail}"


#: The GitLab batch introduced this name for the same class. One implementation,
#: because two would drift on which stream they report.
KubectlError = KubernetesCommandFailed


class KubernetesCommands:
    namespace: str

    def command(self, *args, input_text=None, timeout=120):
        try:
            return subprocess.run(
                ["kubectl", "-n", self.namespace, *args],
                input=input_text,
                capture_output=True,
                text=True,
                check=True,
                timeout=timeout,
            ).stdout
        except subprocess.CalledProcessError as error:
            raise KubernetesCommandFailed(error.returncode, error.cmd, error.stdout, error.stderr) from error

    def apply(self, documents):
        self.command("apply", "-f", "-", input_text=yaml.safe_dump_all(documents, sort_keys=False))
