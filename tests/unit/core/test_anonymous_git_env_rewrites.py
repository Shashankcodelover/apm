"""Regression tests for preserving git URL rewrites in anonymous probes (#7610)."""

from __future__ import annotations

import os
import subprocess

from apm_cli.core.auth import AuthResolver
from apm_cli.core.auth_chain import anonymous_git_env
from apm_cli.deps.git_auth_env import GitAuthEnvBuilder


def _config_entries(env: dict[str, str]) -> list[tuple[str, str]]:
    count = int(env.get("GIT_CONFIG_COUNT", "0") or "0")
    return [
        (env.get(f"GIT_CONFIG_KEY_{i}", ""), env.get(f"GIT_CONFIG_VALUE_{i}", ""))
        for i in range(count)
    ]


def test_anonymous_git_env_preserves_git_config_count_rewrite(tmp_path):
    base = {
        **os.environ,
        "GIT_CONFIG_COUNT": "3",
        "GIT_CONFIG_KEY_0": "url.https://github.com/.insteadOf",
        "GIT_CONFIG_VALUE_0": "git@github.com:",
        "GIT_CONFIG_KEY_1": "credential.helper",
        "GIT_CONFIG_VALUE_1": "store",
        "GIT_CONFIG_KEY_2": "http.extraheader",
        "GIT_CONFIG_VALUE_2": "Authorization: Bearer secret",
    }

    env = anonymous_git_env(AuthResolver(), base)
    entries = _config_entries(env)

    assert ("url.https://github.com/.insteadOf", "git@github.com:") in entries
    assert ("credential.helper", "store") not in entries
    assert ("credential.helper", "") in entries
    assert all("secret" not in value for _, value in entries)

    # Confirm real git applies the rewrite under the produced anonymous env.
    out = subprocess.run(
        ["git", "ls-remote", "--get-url", "git@github.com:org/repo.git"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "https://github.com/org/repo.git"


def test_anonymous_git_env_preserves_gitconfig_file_rewrite(tmp_path):
    cfg = tmp_path / ".gitconfig"
    cfg.write_text(
        '[url "https://github.com/"]\n\tinsteadOf = git@github.com:\n',
        encoding="utf-8",
    )
    base = {**os.environ, "GIT_CONFIG_GLOBAL": str(cfg)}

    env = anonymous_git_env(AuthResolver(), base)
    entries = _config_entries(env)

    assert ("url.https://github.com/.insteadOf", "git@github.com:") in entries
    out = subprocess.run(
        ["git", "ls-remote", "--get-url", "git@github.com:org/repo.git"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert out.stdout.strip() == "https://github.com/org/repo.git"


def test_anonymous_git_env_drops_rewrite_with_userinfo():
    base = {
        **os.environ,
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "url.https://user:pass@github.com/.insteadOf",
        "GIT_CONFIG_VALUE_0": "git@github.com:",
    }

    env = anonymous_git_env(AuthResolver(), base)
    entries = _config_entries(env)

    assert not any(key.lower().startswith("url.") for key, _ in entries)


def test_anonymous_git_env_no_rewrite_adds_no_url_keys(monkeypatch, tmp_path):
    empty_cfg = tmp_path / "empty.gitconfig"
    empty_cfg.write_text("", encoding="utf-8")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(empty_cfg))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for key in list(os.environ):
        if key == "GIT_CONFIG_COUNT" or key.startswith(("GIT_CONFIG_KEY_", "GIT_CONFIG_VALUE_")):
            monkeypatch.delenv(key, raising=False)

    env = anonymous_git_env(AuthResolver(), dict(os.environ))
    entries = _config_entries(env)

    assert not any(key.lower().startswith("url.") for key, _ in entries)


def test_noninteractive_env_preserves_url_rewrite_and_drops_credential_helper():
    base = {
        **os.environ,
        "GIT_CONFIG_COUNT": "2",
        "GIT_CONFIG_KEY_0": "url.https://github.com/.insteadOf",
        "GIT_CONFIG_VALUE_0": "git@github.com:",
        "GIT_CONFIG_KEY_1": "credential.helper",
        "GIT_CONFIG_VALUE_1": "store",
    }

    env = GitAuthEnvBuilder.noninteractive_env(base, suppress_credential_helpers=False)
    entries = _config_entries(env)

    assert entries == [("url.https://github.com/.insteadOf", "git@github.com:")]
