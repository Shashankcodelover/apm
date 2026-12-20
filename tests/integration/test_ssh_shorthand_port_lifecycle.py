"""Real-binary lifecycle contract: ``--ssh`` on ``host:PORT/owner/repo`` uses default SSH port (#7304).

A shorthand dependency with an HTTPS port (``host:8443/owner/repo``) declares
the HTTPS port, not an SSH port. Installing it with ``apm install --ssh``
across GHES, GitLab, and generic Git hosts must connect over SSH on the default
port (22) and never attempt an SSH connection to port 8443, while an explicit
``ssh://git@host:2222/owner/repo`` still connects to 2222 and installing without
``--ssh`` still targets HTTPS on port 8443.
"""

from __future__ import annotations

import http.server
import json
import os
import shutil
import socketserver
import sys
import threading
from pathlib import Path
from typing import ClassVar

import pytest

from apm_cli.utils.yaml_io import dump_yaml, load_yaml
from tests.utils.apm_lifecycle_runner import ApmLifecycleRunner, CommandResult
from tests.utils.isolated_apm_environment import IsolatedApmEnvironment
from tests.utils.local_git_repository import LocalGitRepositoryFactory
from tests.utils.local_package import LocalPackageFactory

pytestmark = [
    pytest.mark.e2e,
    pytest.mark.integration,
    pytest.mark.requires_apm_binary,
    pytest.mark.promise(
        "P-LAW-outcome.transport_parity",
        "P-LAW-outcome.status_matches_state",
    ),
]

_SKILL_NAME = "ssh-port-skill"
_SKILL_TEXT = "---\nname: ssh-port-skill\ndescription: Shorthand port SSH fixture\n---\nHello.\n"
_HTTPS_PORT = 8443
_SSH_CUSTOM_PORT = 2222
_DEFAULT_SSH_PORT = 22


class _RecordingProxyHandler(http.server.BaseHTTPRequestHandler):
    """Loopback proxy that logs HTTP/CONNECT targets and refuses external traffic."""

    recorded: ClassVar[list[dict[str, str]]] = []
    lock: ClassVar[threading.Lock] = threading.Lock()

    def do_CONNECT(self) -> None:
        with self.lock:
            self.recorded.append({"method": "CONNECT", "target": self.path})
        self.send_error(502, "Recorded proxy refusal")

    def do_GET(self) -> None:
        with self.lock:
            self.recorded.append({"method": "GET", "target": self.path})
        self.send_error(502, "Recorded proxy refusal")

    def log_message(self, format: str, *args: object) -> None:
        return


class _ThreadingProxyServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True


def _write_ssh_port_shim(helper: Path, *, log: Path, origin: Path, git: str) -> None:
    """Write an ``ssh`` stand-in recording host/port and serving only valid SSH ports."""
    helper.write_text(
        "import json, shlex, subprocess, sys\n"
        "from pathlib import Path\n"
        "args = sys.argv[1:]\n"
        "if '-G' in args:\n"
        "    sys.exit(0)\n"
        "port = 22\n"
        "i = 0\n"
        "while i < len(args):\n"
        "    if args[i] == '-p' and i + 1 < len(args):\n"
        "        port = int(args[i + 1])\n"
        "        i += 2\n"
        "        continue\n"
        "    if args[i].startswith('-p') and args[i][2:].isdigit():\n"
        "        port = int(args[i][2:])\n"
        "    i += 1\n"
        "remote_cmd = args[-1]\n"
        "target = args[-2]\n"
        "host = target.split('@', 1)[-1]\n"
        f"with Path({str(log)!r}).open('a', encoding='utf-8') as stream:\n"
        "    stream.write(json.dumps({'host': host, 'port': port, 'target': target, 'cmd': remote_cmd}) + '\\n')\n"
        f"if port == {_HTTPS_PORT}:\n"
        "    sys.stderr.write(f'ssh: connect to host {{host}} port {{port}}: Connection refused\\n')\n"
        "    sys.exit(255)\n"
        "tokens = shlex.split(remote_cmd)\n"
        "assert tokens[0] == 'git-upload-pack', args\n"
        f"rc = subprocess.run([{git!r}, 'upload-pack', {str(origin)!r}]).returncode\n"
        "sys.exit(rc)\n",
        encoding="ascii",
    )


def _read_ssh_events(log: Path) -> list[dict[str, object]]:
    if not log.exists():
        return []
    return [
        json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()
    ]


def _assert_ok(result: CommandResult) -> None:
    assert result.returncode == 0, f"{result.command}\n{result.stdout}\n{result.stderr}"


@pytest.mark.parametrize(
    ("host", "extra_env"),
    [
        ("ghes.ex", {"GITHUB_HOST": "ghes.ex"}),
        ("gl.ex", {"GITLAB_HOST": "gl.ex"}),
        ("git.ex", {}),
    ],
    ids=["ghes", "gitlab", "generic"],
)
def test_shorthand_https_port_uses_default_ssh_port_with_flag(
    tmp_path: Path,
    apm_binary_path: Path,
    host: str,
    extra_env: dict[str, str],
) -> None:
    """``apm install --ssh host:8443/owner/repo`` connects on SSH port 22, never 8443."""
    isolated = IsolatedApmEnvironment.create(tmp_path / "s", base_env=dict(os.environ))
    environment = isolated.subprocess_env()
    repositories = LocalGitRepositoryFactory(isolated.repository_root, env=environment)
    repository = repositories.create("pkg")
    packages = LocalPackageFactory(repository.worktree / "p")
    pkg = packages.create("pkg")
    packages.add_skill(pkg, _SKILL_NAME, _SKILL_TEXT)
    shutil.copytree(pkg.root, repository.worktree, dirs_exist_ok=True)
    shutil.rmtree(repository.worktree / "p")
    commit = repositories.commit(repository, message="Seed shorthand port SSH fixture")

    git = shutil.which("git")
    assert git is not None
    ssh_log = isolated.root / "ssh.jsonl"
    helper = isolated.root / "ssh_shim.py"
    _write_ssh_port_shim(helper, log=ssh_log, origin=repository.origin, git=git)

    _RecordingProxyHandler.recorded = []
    server = _ThreadingProxyServer(("127.0.0.1", 0), _RecordingProxyHandler)
    proxy_url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        ssh_cmd = f'"{Path(sys.executable).as_posix()}" "{helper.as_posix()}"'
        environment.update(
            GIT_SSH_COMMAND=ssh_cmd,
            GIT_SSH_VARIANT="ssh",
            GIT_ALLOW_PROTOCOL="file:ssh",
            HTTPS_PROXY=proxy_url,
            https_proxy=proxy_url,
            APM_NO_CACHE="1",
            APM_PROGRESS="never",
            APM_DISABLE_UPDATE_CHECK="1",
            **extra_env,
        )

        project = isolated.work_root / "c"
        project.mkdir()
        (project / ".github").mkdir()
        dump_yaml(
            {
                "name": "c",
                "version": "1.0.0",
                "targets": ["copilot"],
            },
            project / "apm.yml",
        )

        runner = ApmLifecycleRunner((str(apm_binary_path),))
        result = runner.run(
            ("install", "--target", "copilot", "--ssh", f"{host}:{_HTTPS_PORT}/o/r"),
            cwd=project,
            env=environment,
            scenario_id=f"ssh-port-{host}",
        )
        _assert_ok(result)

        events = _read_ssh_events(ssh_log)
        assert events, "expected SSH connections during --ssh install"
        assert {e["host"] for e in events} == {host}
        assert {e["port"] for e in events} == {_DEFAULT_SSH_PORT}
        assert not any(e["port"] == _HTTPS_PORT for e in events)
        assert _RecordingProxyHandler.recorded == []

        locked = load_yaml(project / "apm.lock.yaml")["dependencies"]
        assert len(locked) == 1
        assert locked[0]["resolved_commit"] == commit.sha

        # Remedy verification: follow the pin hint printed on stdout if present.
        pinned_spec = f"{host}:{_HTTPS_PORT}/o/r#{commit.sha}"
        assert pinned_spec in result.stdout
        repin = runner.run(
            ("install", "--target", "copilot", "--ssh", pinned_spec),
            cwd=project,
            env=environment,
            scenario_id=f"ssh-port-{host}-pin",
        )
        _assert_ok(repin)
    finally:
        server.shutdown()
        server.server_close()


def test_ssh_port_controls(
    tmp_path: Path,
    apm_binary_path: Path,
) -> None:
    """Explicit ``ssh://...:2222`` keeps 2222; shorthand without ``--ssh`` uses HTTPS 8443."""
    isolated = IsolatedApmEnvironment.create(tmp_path / "k", base_env=dict(os.environ))
    environment = isolated.subprocess_env()
    repositories = LocalGitRepositoryFactory(isolated.repository_root, env=environment)
    repository = repositories.create("ctrl")
    packages = LocalPackageFactory(repository.worktree / "p")
    pkg = packages.create("ctrl")
    packages.add_skill(pkg, _SKILL_NAME, _SKILL_TEXT)
    shutil.copytree(pkg.root, repository.worktree, dirs_exist_ok=True)
    shutil.rmtree(repository.worktree / "p")
    repositories.commit(repository, message="Seed control fixture")

    git = shutil.which("git")
    assert git is not None
    ssh_log = isolated.root / "ssh.jsonl"
    helper = isolated.root / "ssh_shim.py"
    _write_ssh_port_shim(helper, log=ssh_log, origin=repository.origin, git=git)

    _RecordingProxyHandler.recorded = []
    server = _ThreadingProxyServer(("127.0.0.1", 0), _RecordingProxyHandler)
    proxy_url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        host = "git.ex"
        env_ssh = dict(environment)
        ssh_cmd = f'"{Path(sys.executable).as_posix()}" "{helper.as_posix()}"'
        env_ssh.update(
            GIT_SSH_COMMAND=ssh_cmd,
            GIT_SSH_VARIANT="ssh",
            GIT_ALLOW_PROTOCOL="file:ssh",
            HTTPS_PROXY=proxy_url,
            https_proxy=proxy_url,
            APM_NO_CACHE="1",
            APM_PROGRESS="never",
            APM_DISABLE_UPDATE_CHECK="1",
        )

        project_ssh = isolated.work_root / "c1"
        project_ssh.mkdir()
        (project_ssh / ".github").mkdir()
        dump_yaml(
            {
                "name": "c1",
                "version": "1.0.0",
                "targets": ["copilot"],
                "dependencies": {"apm": [f"ssh://git@{host}:{_SSH_CUSTOM_PORT}/o/r"]},
            },
            project_ssh / "apm.yml",
        )
        runner = ApmLifecycleRunner((str(apm_binary_path),))
        ok_explicit = runner.run(
            ("install", "--target", "copilot", "--ssh"),
            cwd=project_ssh,
            env=env_ssh,
            scenario_id="explicit-ssh-2222",
        )
        _assert_ok(ok_explicit)
        events = _read_ssh_events(ssh_log)
        assert {e["host"] for e in events} == {host}
        assert {e["port"] for e in events} == {_SSH_CUSTOM_PORT}
        assert _RecordingProxyHandler.recorded == []

        # Control: shorthand host:8443 without --ssh attempts HTTPS on 8443, never SSH.
        ssh_log.unlink(missing_ok=True)
        env_https = dict(env_ssh)
        env_https["GIT_ALLOW_PROTOCOL"] = "file:https:ssh"
        project_https = isolated.work_root / "c2"
        project_https.mkdir()
        (project_https / ".github").mkdir()
        dump_yaml(
            {"name": "c2", "version": "1.0.0", "targets": ["copilot"]},
            project_https / "apm.yml",
        )
        res_https = runner.run(
            ("install", "--target", "copilot", f"{host}:{_HTTPS_PORT}/o/r"),
            cwd=project_https,
            env=env_https,
            scenario_id="default-https-8443",
        )
        assert res_https.returncode != 0
        assert _read_ssh_events(ssh_log) == []
        assert any(
            req["target"] == f"{host}:{_HTTPS_PORT}" for req in _RecordingProxyHandler.recorded
        ), _RecordingProxyHandler.recorded
    finally:
        server.shutdown()
        server.server_close()
