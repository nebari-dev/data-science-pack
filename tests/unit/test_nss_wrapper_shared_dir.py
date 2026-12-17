"""Exercise the postStart hook across spawns that reuse one home volume.

A local ~/shared can hold private files. Enabling shared storage must
preserve them on the home volume. Losing group access or disabling shared
storage must clear stale symlinks without following them.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
import types

import pytest
from conftest import FakeConfig, load_config_module

# 01-spawner.py imports z2jh.get_config; stub it like the storage test does.
_z2jh = types.ModuleType("z2jh")
_z2jh.get_config = lambda key, default=None: default
sys.modules.setdefault("z2jh", _z2jh)


class FakeSpawner:
    """Records the bits `_setup_nss_wrapper` mutates."""

    def __init__(self):
        self.environment = {}
        self.lifecycle_hooks = None


def _load_spawner_module(shared_storage_enabled: bool):
    c = FakeConfig()
    # Drive the module-level `shared_storage_enabled` global via the
    # custom.shared-storage-enabled chart config.
    custom = {
        "custom.shared-storage-enabled": shared_storage_enabled,
        "custom.shared-storage-groups": [],
        "custom.shared-storage-mount-prefix": "/shared",
        "custom.storage-capacity": "20Gi",
    }
    z2jh = sys.modules["z2jh"]
    z2jh.get_config = lambda key, default=None: custom.get(key, default)
    return load_config_module("01-spawner.py", inject_c=c)


def _poststart_cmd(spawner: FakeSpawner) -> str:
    """Extract the joined sh -c command string from the registered hook."""
    cmd_list = spawner.lifecycle_hooks["postStart"]["exec"]["command"]
    assert cmd_list[:2] == ["/bin/sh", "-c"]
    return cmd_list[2]


def _run_poststart(tmp_path, *, enabled=True, groups=("data",), fail=None):
    """Run the generated hook with a private home and a separate fake mount."""
    mod = _load_spawner_module(shared_storage_enabled=enabled)
    mod.shared_storage_mount_prefix = str(tmp_path / "mount")
    spawner = FakeSpawner()
    asyncio.run(mod._setup_nss_wrapper(spawner, "alice@example.test", groups=groups))

    # Confine the hook's writes to tmp_path and skip the VS Code installer.
    (tmp_path / "home").mkdir(exist_ok=True)
    cmd = _poststart_cmd(spawner).replace("/home/jovyan", "./home")
    cmd = cmd.replace("/tmp/passwd", "./passwd").replace("/tmp/group", "./group")
    setup = "timeout() { return 1; }\n"
    if fail:
        setup += f"{fail}() {{ return 1; }}\n"
    return subprocess.run(
        ["/bin/sh", "-c", setup + cmd],
        cwd=tmp_path,
        check=fail is None,
        capture_output=True,
        text=True,
    )


def test_enabling_shared_storage_preserves_private_files_across_spawns(tmp_path):
    """The user's only copy of a private file may be in ~/shared."""
    _run_poststart(tmp_path, enabled=False)
    home = tmp_path / "home"
    shared = home / "shared"
    private = shared / "data" / "private.txt"
    private.write_text("local only")
    mount = tmp_path / "mount"
    (mount / "data").mkdir(parents=True)
    (mount / "data" / "public.txt").write_text("shared")

    for _ in range(2):
        _run_poststart(tmp_path)
        assert shared.is_symlink() and shared.resolve() == mount
        assert (shared / "data" / "public.txt").read_text() == "shared"
        assert not list(mount.rglob("private.txt"))
        backups = list(home.glob("shared-local.*"))
        assert len(backups) == 1
        backup = backups[0]
        assert backup.stat().st_mode & 0o077 == 0
        assert (backup / "shared" / "data" / "private.txt").read_text() == "local only"


def test_repeated_transitions_preserve_each_local_copy(tmp_path):
    """New work saved while sharing is off needs its own backup."""
    home = tmp_path / "home"
    home.mkdir()
    # A user may have created a regular file at ~/shared before the first mount.
    (home / "shared").write_text("first")
    _run_poststart(tmp_path)
    (first,) = home.glob("shared-local.*/shared")

    _run_poststart(tmp_path, enabled=False)
    (home / "shared" / "data" / "private.txt").write_text("second")
    _run_poststart(tmp_path)

    (second,) = home.glob("shared-local.*/shared/data/private.txt")
    assert first.read_text() == "first"
    assert second.read_text() == "second"


@pytest.mark.parametrize("failure", ["mktemp", "mv"])
def test_failed_backup_leaves_local_directory_intact(tmp_path, failure):
    """Stop before linking if the original files cannot be preserved."""
    shared = tmp_path / "home" / "shared"
    shared.mkdir(parents=True)
    (shared / "private.txt").write_text("local only")

    result = _run_poststart(tmp_path, fail=failure)

    assert result.returncode != 0
    assert "Refusing to replace" in result.stderr
    assert not shared.is_symlink()
    assert (shared / "private.txt").read_text() == "local only"
    assert not list(shared.parent.glob("shared-local.*"))


def test_no_groups_clears_dangling_symlink_and_preserves_real_directory(tmp_path):
    """A dangling link can make mkdir -p fail and trap the pod in a restart loop."""
    shared = tmp_path / "home" / "shared"
    shared.parent.mkdir()
    shared.symlink_to(tmp_path / "missing")
    _run_poststart(tmp_path, groups=[])
    assert not shared.is_symlink() and not shared.exists()

    shared.mkdir()
    (shared / "private.txt").touch()
    _run_poststart(tmp_path, groups=[])
    assert (shared / "private.txt").is_file()


def test_disabling_shared_storage_creates_only_local_group_dirs(tmp_path):
    """Following the old link would create private folders on the group share."""
    shared = tmp_path / "home" / "shared"
    mount = tmp_path / "mount"
    mount.mkdir()
    _run_poststart(tmp_path)
    assert shared.is_symlink()

    _run_poststart(tmp_path, enabled=False, groups=["data", "ml"])
    assert not shared.is_symlink()
    assert (shared / "data").is_dir() and (shared / "ml").is_dir()
    assert not list(mount.iterdir())

    (shared / "data" / "private.txt").touch()
    _run_poststart(tmp_path, enabled=False)
    assert (shared / "data" / "private.txt").is_file()


def test_poststart_installs_activity_reporter_extension_nonfatally():
    """Every spawn installs the bundled activity-reporter vsix into the
    PVC-backed extensions dir (idempotent; --force handles upgrades). The
    braces + `|| true` isolate the install: with a bare `a && b || true`,
    a failure of the nss-wrapper printf commands would ALSO be masked,
    and a failed install would CrashLoop the pod without the guard.

    Two additional properties pinned here:
      * `timeout 60` bounds the install's runtime so a hung
        `code-server --install-extension` (e.g. a wedged extensions-dir
        mount) cannot stall pod startup indefinitely.
      * `${CODE_EXTENSIONSDIR:+--extensions-dir "$CODE_EXTENSIONSDIR"}`
        mirrors the --extensions-dir flag the vscode proxy entry
        (images/nebi/jupyter_server_config.py) passes when
        CODE_EXTENSIONSDIR is set, so the extension is installed into the
        SAME directory VS Code itself reads extensions from.
    """
    mod = _load_spawner_module(shared_storage_enabled=False)
    spawner = FakeSpawner()
    asyncio.run(mod._setup_nss_wrapper(spawner, "alice", []))
    cmd = _poststart_cmd(spawner)
    assert (
        '{ timeout 60 code-server --install-extension '
        '/opt/code-server-extensions/nebari-activity-reporter.vsix '
        '${CODE_EXTENSIONSDIR:+--extensions-dir "$CODE_EXTENSIONSDIR"} '
        '--force || true; }' in cmd
    )
