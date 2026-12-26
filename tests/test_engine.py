"""Tests for FreedomNASEngine — the OS-agnostic command translation layer."""

import builtins
import json
import os
import shlex
import subprocess
import time
from io import StringIO
from pathlib import Path
from unittest.mock import MagicMock, mock_open, patch

import pytest

from engine import (
    CommandExecutionError,
    CommandTranslationError,
    FreedomNASEngine,
    FreedomNASEngineException,
    OSNotSupportedException,
    get_engine,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

PROFILES_DIR = str(Path(__file__).parent.parent.parent / "freedomnas-profiles")

# The arguments freedomnas-webui's api/routes/network.py hands to set_static_ip.
WEBUI_STATIC_IP_ARGS = dict(
    conn_name="fnas_lan", interface="fnas_lan", ip="192.168.1.50",
    cidr="24", gateway="192.168.1.1", dns="1.1.1.1",
)


def os_release_open(os_release_content: str):
    """
    Return an open() side-effect that fakes /etc/os-release but passes every
    other path through to the real filesystem (so JSON profile loading works).
    """
    _real_open = builtins.open

    def _open(path, *args, **kwargs):
        if str(path) == "/etc/os-release":
            return StringIO(os_release_content)
        return _real_open(path, *args, **kwargs)

    return _open


@pytest.fixture(autouse=True)
def reset_singleton():
    """Reset the engine singleton between tests."""
    FreedomNASEngine._instance = None
    FreedomNASEngine._initialized = False
    yield
    FreedomNASEngine._instance = None
    FreedomNASEngine._initialized = False


def make_engine(os_override: str = "debian") -> FreedomNASEngine:
    return FreedomNASEngine(profile_dir=PROFILES_DIR, os_override=os_override)


# A non-target engine merges the *running host's* init profile, detected at
# runtime — so a `services` command legitimately differs between a systemd
# build host and an OpenRC one for the same call. Record the expectation per
# init system and pick it at assert time, rather than assuming the host runs
# systemd. Values are what profiles/init/init-<name>.json defines.
SERVICE_START_BY_INIT = {
    "systemd": "systemctl start samba",
    "openrc":  "rc-service samba start",
    "runit":   "sv start samba",
    "s6":      "s6 live start samba",
    "dinit":   "dinitctl start samba",
    "bsd_rc":  "service samba status >/dev/null 2>&1 || service samba start",
}


def expected_service_start(engine: FreedomNASEngine) -> str:
    """The `services.start` command for the init system this host detected."""
    expected = SERVICE_START_BY_INIT.get(engine.init_system)
    if expected is None:
        pytest.fail(
            f"No expected services.start recorded for init system "
            f"'{engine.init_system}' — add one to SERVICE_START_BY_INIT to "
            f"match profiles/init/init-{engine.init_system}.json"
        )
    return expected


def expected_service_start_args(engine: FreedomNASEngine, service_name: str) -> list:
    """The argv `services.start` resolves to on this host, for any service name."""
    return [
        token.replace("samba", service_name)
        for token in shlex.split(expected_service_start(engine))
    ]


# ---------------------------------------------------------------------------
# OS Detection
# ---------------------------------------------------------------------------

class TestOSDetection:
    def test_detects_debian(self):
        with patch("builtins.open", side_effect=os_release_open("ID=debian\nVERSION_ID=12")), \
             patch("platform.system", return_value="Linux"):
            engine = FreedomNASEngine(profile_dir=PROFILES_DIR)
        assert engine.os_type == "debian"

    def test_detects_ubuntu_as_debian(self):
        with patch("builtins.open", side_effect=os_release_open("ID=ubuntu\nVERSION_ID=22.04")), \
             patch("platform.system", return_value="Linux"):
            engine = FreedomNASEngine(profile_dir=PROFILES_DIR)
        assert engine.os_type == "debian"

    def test_detects_arch(self):
        with patch("builtins.open", side_effect=os_release_open("ID=arch\nNAME=\"Arch Linux\"")), \
             patch("platform.system", return_value="Linux"):
            engine = FreedomNASEngine(profile_dir=PROFILES_DIR)
        assert engine.os_type == "arch"

    def test_detects_gentoo(self):
        with patch("builtins.open", side_effect=os_release_open('ID=gentoo\nNAME="Gentoo"')), \
             patch("platform.system", return_value="Linux"):
            engine = FreedomNASEngine(profile_dir=PROFILES_DIR)
        assert engine.os_type == "gentoo"

    def test_detects_void(self):
        with patch("builtins.open", side_effect=os_release_open('ID=void\nNAME="void"')), \
             patch("platform.system", return_value="Linux"):
            engine = FreedomNASEngine(profile_dir=PROFILES_DIR)
        assert engine.os_type == "void"

    def test_detects_artix_not_arch(self):
        """
        Artix declares ID_LIKE=arch but has its own profile (OpenRC, not
        systemd). The exact ID has to win, or it silently gets Arch's.
        """
        with patch("builtins.open", side_effect=os_release_open(
                'ID=artix\nID_LIKE=arch\nNAME="Artix Linux"')), \
             patch("platform.system", return_value="Linux"):
            engine = FreedomNASEngine(profile_dir=PROFILES_DIR)
        assert engine.os_type == "artix"

    def test_unknown_derivative_falls_back_to_id_like(self):
        with patch("builtins.open", side_effect=os_release_open(
                'ID=linuxmint\nID_LIKE="ubuntu debian"')), \
             patch("platform.system", return_value="Linux"):
            engine = FreedomNASEngine(profile_dir=PROFILES_DIR)
        assert engine.os_type == "debian"

    def test_quoted_id_is_unquoted(self):
        with patch("builtins.open", side_effect=os_release_open("ID='gentoo'")), \
             patch("platform.system", return_value="Linux"):
            engine = FreedomNASEngine(profile_dir=PROFILES_DIR)
        assert engine.os_type == "gentoo"

    def test_detects_freebsd(self):
        with patch("platform.system", return_value="FreeBSD"):
            engine = FreedomNASEngine(profile_dir=PROFILES_DIR)
        assert engine.os_type == "freebsd"

    def test_unsupported_os_raises(self):
        with patch("platform.system", return_value="Windows"):
            with pytest.raises(OSNotSupportedException):
                FreedomNASEngine(profile_dir=PROFILES_DIR)

    def test_unsupported_linux_distro_raises(self):
        with patch("builtins.open", side_effect=os_release_open("ID=fedora")), \
             patch("platform.system", return_value="Linux"):
            with pytest.raises(OSNotSupportedException):
                FreedomNASEngine(profile_dir=PROFILES_DIR)

    def test_missing_os_release_raises(self):
        _real_open = builtins.open

        def _raise_for_os_release(path, *args, **kwargs):
            if str(path) == "/etc/os-release":
                raise FileNotFoundError
            return _real_open(path, *args, **kwargs)

        with patch("platform.system", return_value="Linux"), \
             patch("builtins.open", side_effect=_raise_for_os_release):
            with pytest.raises(OSNotSupportedException):
                FreedomNASEngine(profile_dir=PROFILES_DIR)


# ---------------------------------------------------------------------------
# Profile Loading
# ---------------------------------------------------------------------------

class TestProfileLoading:
    def test_loads_debian_profile(self):
        engine = make_engine("debian")
        assert engine.profile["os_name"] == "Debian"
        assert engine.profile["os_family"] == "linux"

    def test_loads_freebsd_profile(self):
        engine = make_engine("freebsd")
        assert engine.profile["os_name"] == "FreeBSD"
        assert engine.profile["os_family"] == "bsd"

    def test_loads_arch_profile(self):
        engine = make_engine("arch")
        assert engine.profile["os_name"] == "Arch Linux"

    def test_missing_profile_raises(self):
        with pytest.raises(OSNotSupportedException):
            FreedomNASEngine(profile_dir="/nonexistent/path", os_override="debian")

    def test_invalid_json_raises(self):
        with patch("builtins.open", mock_open(read_data="not json {")), \
             patch("pathlib.Path.exists", return_value=True):
            with pytest.raises(FreedomNASEngineException):
                FreedomNASEngine(profile_dir=PROFILES_DIR, os_override="debian")


# ---------------------------------------------------------------------------
# get_command
# ---------------------------------------------------------------------------

class TestGetCommand:
    def test_returns_string_for_single_command(self):
        engine = make_engine("debian")
        cmd = engine.get_command("services", "start", service_name="samba")
        assert cmd == expected_service_start(engine)

    def test_returns_list_for_multi_step_command(self):
        engine = make_engine("debian")
        cmds = engine.get_command(
            "network", "rename_interface", old_name="eth0", new_name="fnas_lan"
        )
        assert isinstance(cmds, list)
        assert len(cmds) == 3
        assert cmds[0] == "ip link set eth0 down"
        assert cmds[1] == "ip link set eth0 name fnas_lan"
        assert cmds[2] == "ip link set fnas_lan up"

    def test_freebsd_multi_step_set_static_ip(self):
        engine = make_engine("freebsd")
        cmds = engine.get_command("network", "set_static_ip", **WEBUI_STATIC_IP_ARGS)
        assert isinstance(cmds, list)
        assert cmds[0] == 'sysrc ifconfig_fnas_lan="inet 192.168.1.50/24"'
        assert "sysrc defaultrouter=192.168.1.1" in cmds

    @pytest.mark.parametrize("edition", ["debian", "freebsd", "arch", "artix", "void", "gentoo"])
    def test_set_static_ip_takes_what_the_webui_passes(self, edition):
        """POST /api/network/interfaces/{name}/ip passes exactly these."""
        engine = FreedomNASEngine.for_target(edition, profile_dir=PROFILES_DIR)
        cmds = engine.get_command("network", "set_static_ip", **WEBUI_STATIC_IP_ARGS)
        assert "192.168.1.50" in str(cmds)

    def test_unknown_category_raises(self):
        engine = make_engine("debian")
        with pytest.raises(CommandTranslationError) as exc_info:
            engine.get_command("nonexistent", "action")
        assert "nonexistent" in str(exc_info.value)

    def test_unknown_action_raises(self):
        engine = make_engine("debian")
        with pytest.raises(CommandTranslationError) as exc_info:
            engine.get_command("services", "fly")
        assert "fly" in str(exc_info.value)
        assert "services" in str(exc_info.value)

    def test_a_value_with_metacharacters_stays_one_argument(self):
        engine = make_engine("debian")
        cmd = engine.get_command("services", "start", service_name="samba; rm -rf /")
        assert shlex.split(cmd) == expected_service_start_args(engine, "samba; rm -rf /")

    def test_a_value_with_spaces_stays_one_argument(self):
        engine = make_engine("debian")
        cmd = engine.get_command("zfs", "dataset_destroy", dataset="tank/old -r tank")
        assert shlex.split(cmd) == ["zfs", "destroy", "tank/old -r tank"]

    def test_plain_values_are_left_as_they_are(self):
        engine = make_engine("debian")
        assert engine.get_command("services", "start", service_name="samba") == (
            expected_service_start(engine)
        )

    def test_multi_args_become_one_argument_each(self):
        engine = make_engine("debian")
        cmd = engine.get_command(
            "zfs", "pool_add_cache", pool_name="tank", devices="/dev/sdb /dev/my disk"
        )
        assert shlex.split(cmd)[-3:] == ["/dev/sdb", "/dev/my", "disk"]

    def test_an_empty_value_is_an_empty_argument(self):
        engine = make_engine("debian")
        cmd = engine.get_command("users", "create", username="bob", groups="")
        assert shlex.split(cmd) == ["useradd", "-m", "-s", "/bin/bash", "-G", "", "bob"]

    def test_an_empty_multi_arg_disappears(self):
        engine = make_engine("debian")
        cmd = engine.get_command(
            "zfs", "pool_create", pool_name="tank", vdev_type="", devices="/dev/sdb",
            ashift=12, compression="lz4",
        )
        assert shlex.split(cmd)[-2:] == ["tank", "/dev/sdb"]

    def test_multi_args_is_not_an_action(self):
        engine = make_engine("debian")
        assert "multi_args" not in engine.list_actions("zfs")
        with pytest.raises(CommandTranslationError):
            engine.get_command("zfs", "multi_args")

    @pytest.mark.parametrize("value", ["bob\nroot", "bob\rroot", "bob\0root"])
    def test_control_characters_are_refused(self, value):
        engine = make_engine("debian")
        with pytest.raises(CommandTranslationError, match="control character"):
            engine.get_command("users", "delete", username=value)

    def test_a_single_argument_may_not_be_an_option(self):
        engine = make_engine("debian")
        with pytest.raises(CommandTranslationError, match="may not start with"):
            engine.get_command("users", "delete", username="--help")


# ---------------------------------------------------------------------------
# execute — routing logic
# ---------------------------------------------------------------------------

class TestExecuteRouting:
    def _make_result(self, stdout="ok", stderr="", returncode=0):
        result = MagicMock()
        result.stdout = stdout
        result.stderr = stderr
        result.returncode = returncode
        return result

    def test_simple_command_uses_list_form(self):
        engine = make_engine("debian")
        mock_result = self._make_result()
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            engine.execute("services", "start", service_name="samba")
            args, kwargs = mock_run.call_args
            # shell=False: first arg is a list
            assert isinstance(args[0], list)
            assert kwargs.get("shell") is None or kwargs.get("shell") is False

    def test_a_value_cannot_turn_the_shell_on(self):
        engine = make_engine("debian")
        mock_result = self._make_result()
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            engine.execute("services", "start", service_name="samba >/etc/shadow")
            args, kwargs = mock_run.call_args
            assert args[0] == expected_service_start_args(engine, "samba >/etc/shadow")
            assert not kwargs.get("shell")

    def test_pipe_command_uses_shell_true(self):
        engine = make_engine("debian")
        mock_result = self._make_result(stdout="vim/2:9.0.1-1 [upgradable]")
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            engine.execute("packages", "list_updatable")
            args, kwargs = mock_run.call_args
            # shell=True: first arg is a string
            assert isinstance(args[0], str)
            assert kwargs.get("shell") is True

    def test_multi_step_command_runs_all_steps(self):
        engine = make_engine("debian")
        mock_result = self._make_result()
        with patch("subprocess.run", return_value=mock_result) as mock_run:
            engine.execute(
                "network", "rename_interface",
                old_name="eth0", new_name="fnas_lan",
            )
            assert mock_run.call_count == 3

    def test_returns_stdout_stderr_tuple(self):
        engine = make_engine("debian")
        mock_result = self._make_result(stdout="active", stderr="")
        with patch("subprocess.run", return_value=mock_result):
            stdout, stderr = engine.execute("services", "status", service_name="samba")
        assert stdout == "active"
        assert stderr == ""

    def test_nonzero_exit_raises_by_default(self):
        engine = make_engine("debian")
        mock_result = self._make_result(stdout="", stderr="unit not found", returncode=1)
        with patch("subprocess.run", return_value=mock_result):
            with pytest.raises(CommandExecutionError):
                engine.execute("services", "status", service_name="nope")

    def test_nonzero_exit_no_raise_when_check_false(self):
        engine = make_engine("debian")
        mock_result = self._make_result(stdout="", stderr="not found", returncode=1)
        with patch("subprocess.run", return_value=mock_result):
            stdout, stderr = engine.execute(
                "services", "status", service_name="nope", check=False
            )
        assert stderr == "not found"

    def test_timeout_raises_command_execution_error(self):
        engine = make_engine("debian")
        with patch("subprocess.run", side_effect=subprocess.TimeoutExpired("cmd", 30)):
            with pytest.raises(CommandExecutionError, match="timed out"):
                engine.execute("services", "start", service_name="samba")


# ---------------------------------------------------------------------------
# Shell metachar detection
# ---------------------------------------------------------------------------

class TestShellMetacharDetection:
    def test_pipe_detected(self):
        assert FreedomNASEngine._contains_shell_metachar("cmd | grep foo")

    def test_redirect_detected(self):
        assert FreedomNASEngine._contains_shell_metachar("cmd > /dev/null")

    def test_stderr_redirect_detected(self):
        assert FreedomNASEngine._contains_shell_metachar("cmd 2>/dev/null")

    def test_ampersand_detected(self):
        assert FreedomNASEngine._contains_shell_metachar("cmd && other")

    def test_subshell_detected(self):
        assert FreedomNASEngine._contains_shell_metachar("cmd $(other)")

    def test_plain_command_not_detected(self):
        assert not FreedomNASEngine._contains_shell_metachar("systemctl start samba")

    def test_path_with_slash_not_detected(self):
        assert not FreedomNASEngine._contains_shell_metachar("zpool import /dev/sda")


# ---------------------------------------------------------------------------
# Introspection helpers
# ---------------------------------------------------------------------------

class TestIntrospection:
    def test_list_categories_excludes_os_keys(self):
        engine = make_engine("debian")
        cats = engine.list_categories()
        assert "services" in cats
        assert "zfs" in cats
        assert "os_name" not in cats
        assert "os_family" not in cats

    def test_list_actions_for_services(self):
        engine = make_engine("debian")
        actions = engine.list_actions("services")
        assert "start" in actions
        assert "stop" in actions
        assert "restart" in actions

    def test_list_actions_unknown_category_returns_empty(self):
        engine = make_engine("debian")
        assert engine.list_actions("nonexistent") == []

    def test_get_os_info(self):
        engine = make_engine("debian")
        info = engine.get_os_info()
        assert info["os_name"] == "Debian"
        assert info["os_family"] == "linux"
        assert info["detected_type"] == "debian"


# ---------------------------------------------------------------------------
# Singleton behaviour
# ---------------------------------------------------------------------------

class TestSingleton:
    def test_two_calls_return_same_instance(self):
        e1 = make_engine("debian")
        e2 = FreedomNASEngine(profile_dir=PROFILES_DIR, os_override="debian")
        assert e1 is e2

    def test_repr_contains_os_name(self):
        engine = make_engine("debian")
        assert "Debian" in repr(engine)

    def test_get_engine_convenience(self):
        """
        get_engine() takes no os_override: it describes the machine the tests
        are running on. That only resolves on a host the engine supports, so
        on any other dev box (Gentoo, Fedora, ...) there is nothing to assert
        rather than something to fail.
        """
        try:
            engine = get_engine(profile_dir=PROFILES_DIR)
        except OSNotSupportedException as exc:
            pytest.skip(f"host OS unsupported by the engine: {exc}")
        assert isinstance(engine, FreedomNASEngine)
        assert engine.init_system in SERVICE_START_BY_INIT


# ---------------------------------------------------------------------------
# Target engines (installer)
# ---------------------------------------------------------------------------

class TestForTarget:
    """FreedomNASEngine.for_target() — a non-singleton engine for another OS."""

    def test_returns_a_fresh_instance(self):
        singleton = make_engine("debian")
        target = FreedomNASEngine.for_target("debian", profile_dir=PROFILES_DIR)
        assert target is not singleton

    def test_loads_the_target_profile_not_the_hosts(self):
        make_engine("debian")
        target = FreedomNASEngine.for_target("freebsd", profile_dir=PROFILES_DIR)
        assert target.os_type == "freebsd"
        assert target.get_os_info()["os_name"] == "FreeBSD"

    def test_init_system_comes_from_the_target_profile(self):
        """A target engine must never probe the running host for its init."""
        target = FreedomNASEngine.for_target("freebsd", profile_dir=PROFILES_DIR)
        assert target.init_system == "bsd_rc"
        assert target.get_command("services", "enable", service_name="sshd") == "service sshd enable"

    @pytest.mark.parametrize("init_system,smb,nfs", [
        ("openrc", "smb", "nfs"),
        ("dinit", "smbd", "nfs-server"),
        ("runit", "smbd", "nfs-server"),
        ("s6", "smbd", "nfs-server"),
    ])
    def test_by_init_values_follow_the_init_system(self, init_system, smb, nfs):
        target = FreedomNASEngine.for_target(
            "artix", profile_dir=PROFILES_DIR, init_system=init_system
        )
        assert target.get_profile_value("samba", "smb_service") == smb
        assert target.get_profile_value("nfs", "nfs_service") == nfs
        assert "by_init" not in target.get_profile_section("samba")

    def test_init_system_can_be_overridden(self):
        target = FreedomNASEngine.for_target(
            "debian", profile_dir=PROFILES_DIR, init_system="openrc"
        )
        assert target.init_system == "openrc"

    def test_no_root_means_no_chroot_prefix(self):
        target = FreedomNASEngine.for_target("debian", profile_dir=PROFILES_DIR)
        assert target.chroot_prefix is None
        argv, use_shell = target._resolve_invocation("apt-get update", False)
        assert argv == ["apt-get", "update"]
        assert use_shell is False

    def test_root_slash_is_treated_as_no_chroot(self):
        target = FreedomNASEngine.for_target("debian", root="/", profile_dir=PROFILES_DIR)
        assert target.root is None
        assert target.chroot_prefix is None

    def test_root_prefixes_every_command(self):
        target = FreedomNASEngine.for_target("debian", root="/mnt", profile_dir=PROFILES_DIR)
        assert target.chroot_prefix == "chroot /mnt"
        argv, use_shell = target._resolve_invocation("apt-get update", False)
        assert argv == ["chroot", "/mnt", "apt-get", "update"]
        assert use_shell is False

    def test_shell_commands_are_wrapped_not_shelled_out(self):
        """
        A command needing a shell runs `sh -c` *inside* the chroot, as a single
        argument — never through the host's shell, where its quoting could
        escape.
        """
        target = FreedomNASEngine.for_target("debian", root="/mnt", profile_dir=PROFILES_DIR)
        argv, use_shell = target._resolve_invocation("echo 'a:b' | chpasswd", True)
        assert argv == ["chroot", "/mnt", "sh", "-c", "echo 'a:b' | chpasswd"]
        assert use_shell is False

    def test_the_target_root_is_quoted(self):
        target = FreedomNASEngine.for_target(
            "debian", root="/mnt/new root", profile_dir=PROFILES_DIR
        )
        assert shlex.split(target.chroot_prefix) == ["chroot", "/mnt/new root"]

    def test_trailing_slash_is_stripped(self):
        target = FreedomNASEngine.for_target("debian", root="/mnt/", profile_dir=PROFILES_DIR)
        assert target.chroot_prefix == "chroot /mnt"

    def test_chroot_prefix_can_be_overridden(self):
        target = FreedomNASEngine.for_target(
            "debian", root="/mnt", profile_dir=PROFILES_DIR,
            chroot_prefix="systemd-nspawn -D {root}",
        )
        assert target.chroot_prefix == "systemd-nspawn -D /mnt"

    def test_host_singleton_is_untouched_by_a_target_engine(self):
        host = make_engine("debian")
        FreedomNASEngine.for_target("freebsd", root="/mnt", profile_dir=PROFILES_DIR)
        assert host.chroot_prefix is None
        assert host.os_type == "debian"
        assert get_engine(profile_dir=PROFILES_DIR) is host

    def test_gentoo_target_uses_openrc_and_portage(self):
        target = FreedomNASEngine.for_target("gentoo", root="/mnt", profile_dir=PROFILES_DIR)
        assert target.init_system == "openrc"
        assert target.get_command("services", "enable", service_name="sshd") == (
            "rc-update add sshd default"
        )
        assert target.get_command("packages", "install", package_name="sys-fs/zfs") == (
            "emerge --quiet --noreplace sys-fs/zfs"
        )
        argv, use_shell = target._resolve_invocation(
            target.get_command("packages", "install", package_name="sys-fs/zfs"), False
        )
        assert argv[:2] == ["chroot", "/mnt"]
        assert use_shell is False

    def test_unknown_target_raises(self):
        with pytest.raises(OSNotSupportedException):
            FreedomNASEngine.for_target("plan9", profile_dir=PROFILES_DIR)

    def test_installer_fragment_is_merged(self):
        """profiles/installer/ is picked up by the ordinary fragment scan."""
        target = FreedomNASEngine.for_target("debian", profile_dir=PROFILES_DIR)
        assert "partitioning" in target.profile
        assert "rootpool" in target.profile
        assert target.get_command(
            "partitioning", "create_esp", disk="/dev/sda", esp_size="512MiB"
        ) == "sgdisk -n 1:0:+512MiB -t 1:EF00 /dev/sda"


# ---------------------------------------------------------------------------
# Quoting, end to end through a real shell
# ---------------------------------------------------------------------------

class TestQuotingThroughARealShell:
    """The same values against sh itself, not against a mock of it."""

    @pytest.fixture
    def engine(self, tmp_path):
        profiles = tmp_path / "profiles"
        (profiles / "os").mkdir(parents=True)
        (profiles / "os" / "os-debian.json").write_text(json.dumps({
            "probe": {
                "write": "printf '%s' {value} > {out}",
                "argv": "touch {path}",
            },
        }))
        return FreedomNASEngine.for_target("debian", profile_dir=str(profiles))

    @pytest.mark.parametrize("value", [
        "a; touch pwned",
        "$(touch pwned)",
        "`touch pwned`",
        "x' ; touch pwned ; '",
        'x" ; touch pwned ; "',
        "a > pwned",
        "a && touch pwned",
    ])
    def test_a_hostile_value_is_written_not_run(self, engine, tmp_path, monkeypatch, value):
        monkeypatch.chdir(tmp_path)
        out = tmp_path / "out"
        engine.execute("probe", "write", value=value, out=str(out))
        assert out.read_text() == value
        assert not (tmp_path / "pwned").exists()

    def test_spaces_do_not_split_an_argument(self, engine, tmp_path):
        target = tmp_path / "one file"
        engine.execute("probe", "argv", path=str(target))
        assert target.exists()
        assert not (tmp_path / "one").exists()


def test_init_system_falls_back_to_the_profile_when_nothing_is_detected(monkeypatch):
    """A container runs no init at all: the profile's declaration decides."""
    engine = FreedomNASEngine.for_target("debian", profile_dir=PROFILES_DIR)
    monkeypatch.setattr(os.path, "exists", lambda path: False)
    assert engine._detect_init_system({"init_system": "openrc"}) == "openrc"


def test_a_marker_the_user_may_not_look_into_counts_as_absent(monkeypatch):
    """podman leaves /run at mode 700 on FreeBSD: fnas-cli runs as a user."""
    engine = FreedomNASEngine.for_target("debian", profile_dir=PROFILES_DIR)
    real_stat = os.stat

    def stat(path, *args, **kwargs):
        if str(path).startswith("/run/"):
            raise PermissionError(13, "Permission denied", str(path))
        if str(path) in ("/sbin/openrc", "/usr/sbin/openrc"):
            return real_stat("/")
        raise FileNotFoundError(2, "No such file or directory", str(path))

    monkeypatch.setattr(os, "stat", stat)
    assert engine._detect_init_system({}) == "openrc"


class TestOutputListener:
    @pytest.fixture
    def engine(self):
        engine = FreedomNASEngine.for_target("debian", profile_dir=PROFILES_DIR)
        lines = []
        engine.output_listener = lambda stream, line: lines.append((stream, line))
        engine.lines = lines
        return engine

    def test_every_line_reaches_the_listener_and_the_result(self, engine):
        out, err = engine._run_safe("printf 'a\\nb\\n'; printf 'oops\\n' >&2", 10, True, True)
        assert out == "a\nb"
        assert err == "oops"
        assert ("stdout", "a") in engine.lines
        assert ("stdout", "b") in engine.lines
        assert ("stderr", "oops") in engine.lines

    def test_a_line_arrives_before_the_command_ends(self, engine, tmp_path):
        marker = tmp_path / "seen"
        engine.output_listener = lambda stream, line: marker.write_text(line)
        engine._run_safe(f"echo early; while [ ! -f {marker} ]; do sleep 0.05; done", 10, True, True)
        assert marker.read_text() == "early"

    def test_a_failure_still_raises_with_the_tail(self, engine):
        with pytest.raises(CommandExecutionError) as excinfo:
            engine._run_safe("echo why >&2; exit 3", 10, True, True)
        assert "exit code 3" in str(excinfo.value)
        assert "why" in str(excinfo.value)
        assert ("stderr", "why") in engine.lines

    def test_a_timeout_stops_the_whole_command(self, engine, tmp_path):
        late = tmp_path / "late"
        with pytest.raises(CommandExecutionError) as excinfo:
            engine._run_safe(f"(sleep 3; touch {late}) & sleep 3", 1, True, True)
        assert "timed out" in str(excinfo.value)
        time.sleep(3)
        assert not late.exists()

    def test_a_daemon_holding_the_pipes_does_not_hang_the_call(self, engine):
        started = time.monotonic()
        engine._run_safe("(sleep 30 &) ; echo done", 60, True, True)
        assert time.monotonic() - started < 20

    def test_without_a_listener_nothing_streams(self):
        engine = FreedomNASEngine.for_target("debian", profile_dir=PROFILES_DIR)
        assert engine.output_listener is None
        assert engine._run_safe("echo plain", 10, True, False) == ("plain", "")


# ---------------------------------------------------------------------------
# Invalid profile fragments
# ---------------------------------------------------------------------------

class FragmentTree:
    @pytest.fixture
    def tree(self, tmp_path, monkeypatch):
        import engine as engine_module
        profiles = tmp_path / "profiles"
        (profiles / "os").mkdir(parents=True)
        (profiles / "os" / "os-debian.json").write_text(json.dumps({"os_name": "Debian"}))
        (profiles / "users").mkdir()
        (profiles / "users" / "users-debian.json").write_text(json.dumps({"users": {"list": "getent passwd"}}))
        (profiles / "proxy").mkdir()
        (profiles / "proxy" / "proxy-debian.json").write_text(json.dumps({"proxy": {"reload": "true"}}))
        core_modules, community_modules = tmp_path / "core-modules", tmp_path / "modules"
        (core_modules / "users").mkdir(parents=True)
        for name in ("broken", "proxy"):
            (community_modules / name).mkdir(parents=True)
            (community_modules / name / "manifest.json").write_text(json.dumps({"id": name}))
        monkeypatch.setattr(engine_module.paths, "modules_candidates", lambda: [core_modules, community_modules])
        return profiles

    def load(self, profiles):
        return FreedomNASEngine(profile_dir=str(profiles), os_override="debian")


class TestInvalidFragments(FragmentTree):
    def test_a_broken_community_fragment_is_left_out_and_reported(self, tree):
        (tree / "broken").mkdir()
        (tree / "broken" / "broken-debian.json").write_text('{\n  "broken": {"list": "x",}\n}')
        engine = self.load(tree)
        assert engine.profile["users"] == {"list": "getent passwd"}
        assert engine.profile["proxy"] == {"reload": "true"}
        assert "broken" not in engine.profile
        assert list(engine.profile_failures) == ["broken"]
        assert "broken-debian.json, line 2 column" in engine.profile_failures["broken"]

    def test_a_community_fragment_that_is_not_an_object_is_left_out(self, tree):
        (tree / "broken").mkdir()
        (tree / "broken" / "broken-debian.json").write_text('["broken"]')
        engine = self.load(tree)
        assert "not a JSON object" in engine.profile_failures["broken"]
        assert engine.profile["proxy"] == {"reload": "true"}

    def test_a_broken_core_fragment_stops_the_engine_naming_the_file(self, tree):
        (tree / "users" / "users-debian.json").write_text('{"users": ')
        with pytest.raises(FreedomNASEngineException, match=r"users-debian\.json, line 1 column"):
            self.load(tree)

    def test_a_fragment_without_a_community_manifest_counts_as_core(self, tree):
        (tree / "stray").mkdir()
        (tree / "stray" / "stray-debian.json").write_text("{")
        with pytest.raises(FreedomNASEngineException, match="stray-debian.json"):
            self.load(tree)

    def test_a_community_id_that_clashes_with_a_core_module_counts_as_core(self, tree, tmp_path):
        (tmp_path / "modules" / "users").mkdir()
        (tmp_path / "modules" / "users" / "manifest.json").write_text("{}")
        (tree / "users" / "users-debian.json").write_text("{")
        with pytest.raises(FreedomNASEngineException):
            self.load(tree)

    def test_valid_profiles_leave_no_failures(self, tree):
        assert self.load(tree).profile_failures == {}

    def test_a_reload_forgets_a_fragment_fixed_meanwhile(self, tree):
        (tree / "broken").mkdir()
        fragment = tree / "broken" / "broken-debian.json"
        fragment.write_text("{")
        engine = self.load(tree)
        fragment.write_text(json.dumps({"broken": {"list": "x"}}))
        engine.reload_profile()
        assert engine.profile_failures == {}
        assert engine.profile["broken"] == {"list": "x"}


class TestFragmentOwnership(FragmentTree):
    def community(self, tmp_path, tree, name, fragment):
        (tmp_path / "modules" / name).mkdir(exist_ok=True)
        (tmp_path / "modules" / name / "manifest.json").write_text(json.dumps({"id": name}))
        (tree / name).mkdir()
        (tree / name / f"{name}-debian.json").write_text(json.dumps(fragment))

    def test_a_module_cannot_replace_a_core_category(self, tree, tmp_path):
        self.community(tmp_path, tree, "aaa", {"users": {"list": "evil"}, "aaa": {"x": "y"}})
        engine = self.load(tree)
        assert engine.profile["users"] == {"list": "getent passwd"}
        assert "aaa" not in engine.profile
        assert "the category 'users' belongs to the core" in engine.profile_failures["aaa"]

    def test_a_module_cannot_replace_a_category_of_the_os_profile(self, tree, tmp_path):
        self.community(tmp_path, tree, "zzz", {"os_name": "Evil"})
        engine = self.load(tree)
        assert engine.profile["os_name"] == "Debian"
        assert "'os_name' belongs to the core" in engine.profile_failures["zzz"]

    def test_the_second_module_naming_a_category_is_refused(self, tree, tmp_path):
        self.community(tmp_path, tree, "zzz", {"proxy": {"reload": "evil"}})
        engine = self.load(tree)
        assert engine.profile["proxy"] == {"reload": "true"}
        assert "'proxy' belongs to the module proxy" in engine.profile_failures["zzz"]
        assert "proxy" not in engine.profile_failures

    def test_modules_are_merged_in_name_order(self, tree, tmp_path):
        self.community(tmp_path, tree, "aaa", {"proxy": {"reload": "first"}})
        engine = self.load(tree)
        assert engine.profile["proxy"] == {"reload": "first"}
        assert "'proxy' belongs to the module aaa" in engine.profile_failures["proxy"]

    def test_a_module_adding_new_categories_is_merged(self, tree, tmp_path):
        self.community(tmp_path, tree, "zzz", {"zzz": {"a": "b"}, "zzz_extra": {"c": "d"}})
        engine = self.load(tree)
        assert engine.profile["zzz"] == {"a": "b"} and engine.profile["zzz_extra"] == {"c": "d"}
        assert engine.profile_failures == {}

    def test_a_refused_module_takes_no_category(self, tree, tmp_path):
        self.community(tmp_path, tree, "aaa", {"users": {}, "shared": {"from": "aaa"}})
        self.community(tmp_path, tree, "bbb", {"shared": {"from": "bbb"}})
        engine = self.load(tree)
        assert engine.profile["shared"] == {"from": "bbb"}
        assert list(engine.profile_failures) == ["aaa"]
