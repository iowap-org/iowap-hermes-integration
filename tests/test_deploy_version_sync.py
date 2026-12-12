"""T-269: dashboard/manifest.json and plugin.yaml must stay version-synced.

The catalog installs from plugin.yaml; the Hermes gateway's source-install
update check reads dashboard/manifest.json. Drift (manifest.json 0.3.0 vs
plugin.yaml 0.6.3 — 33 releases behind) reported the wrong version in every
update check. tools/deploy.sh gates on the pair and fails loud BEFORE
installing anything. These tests run deploy.sh against an isolated repo
copy with an isolated HOME — the live plugin dirs are never touched.
"""

import json
import os
import pathlib
import re
import subprocess

_HERE = pathlib.Path(__file__).resolve().parent
_REPO = _HERE.parent
# the pair the gate verifies + the payload deploy.sh installs
_PAYLOAD = (
    "plugin.yaml",
    "dashboard/plugin_api.py",
    "dashboard/manifest.json",
    "desktop/plugin.js",
    "tools/iowap-task",
    "tools/deploy.sh",
)


def _read_version(path: pathlib.Path) -> str:
    m = re.search(r"^version:(.*)$", path.read_text(encoding="utf-8"), re.MULTILINE)
    assert m, f"{path} lost its top-level version key"
    return m.group(1).strip().strip("\"'")


def _fake_repo(tmp_path: pathlib.Path, manifest_version: str | None) -> pathlib.Path:
    """A copy of deploy.sh + its install payload, with an optionally
    drifted manifest.json version (None = copy the synced repo state)."""
    repo = tmp_path / "repo"
    for rel in _PAYLOAD:
        dst = repo / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_text((_REPO / rel).read_text(encoding="utf-8"), encoding="utf-8")
    if manifest_version is not None:
        (repo / "dashboard" / "manifest.json").write_text(
            json.dumps(
                {"name": "iowap", "api": "plugin_api.py", "version": manifest_version},
                indent=2) + "\n",
            encoding="utf-8",
        )
    return repo


def _run_deploy(repo: pathlib.Path, fake_home: pathlib.Path):
    env = dict(os.environ)
    env["HOME"] = str(fake_home)
    return subprocess.run(
        ["bash", str(repo / "tools" / "deploy.sh")],
        capture_output=True, text=True, env=env, timeout=60,
    )


def test_repo_versions_are_synced():
    """Repo invariant (regression lock for the 33-release drift): the
    version the catalog installs (plugin.yaml) is the version the Hermes
    gateway reads (dashboard/manifest.json)."""
    manifest = json.loads(
        (_REPO / "dashboard" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["version"] == _read_version(_REPO / "plugin.yaml")


def test_deploy_fails_loud_on_version_drift(tmp_path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    repo = _fake_repo(tmp_path, manifest_version="0.3.0")

    proc = _run_deploy(repo, fake_home)

    assert proc.returncode == 1
    assert "VERSION DRIFT" in proc.stderr
    assert f"plugin.yaml v{_read_version(repo / 'plugin.yaml')}" in proc.stderr
    assert "v0.3.0" in proc.stderr
    # fail loud BEFORE any install — deploy.sh gates ahead of both the
    # parent-dir mkdir and every install call
    assert not (fake_home / ".hermes").exists()
    assert not (fake_home / ".local" / "bin" / "iowap-task").exists()


def test_deploy_fails_loud_on_unparseable_version(tmp_path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    repo = _fake_repo(tmp_path, manifest_version=None)
    (repo / "dashboard" / "manifest.json").write_text(
        '{"name": "iowap", "api": "plugin_api.py"}\n', encoding="utf-8")

    proc = _run_deploy(repo, fake_home)

    assert proc.returncode == 1
    assert "could not parse version" in proc.stderr
    assert not (fake_home / ".hermes").exists()


def test_deploy_installs_when_versions_synced(tmp_path):
    fake_home = tmp_path / "home"
    fake_home.mkdir()
    repo = _fake_repo(tmp_path, manifest_version=None)  # synced state

    proc = _run_deploy(repo, fake_home)

    assert proc.returncode == 0, proc.stderr
    assert f"version sync ok: v{_read_version(repo / 'plugin.yaml')}" in proc.stdout
    installed = (fake_home / ".hermes" / "plugins" / "iowap" / "dashboard" / "manifest.json")
    assert installed.exists()
    assert (fake_home / ".hermes" / "desktop-plugins" / "iowap" / "plugin.yaml").exists()
    assert (fake_home / ".local" / "bin" / "iowap-task").exists()
    assert json.loads(installed.read_text(encoding="utf-8"))["version"] == _read_version(repo / "plugin.yaml")
