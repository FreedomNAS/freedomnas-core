"""
The login shell of FreedomNAS's accounts.

Administrators log in to fnas-cli (users.cli_shell in the profile), which
opens the edition's own shell (users.login_shell) on `!shell` and hands it
every command run over SSH without a terminal (scp, sftp, rsync, zfs send).
Only the edition's own shell is swapped for fnas-cli: an administrator who
chose another one (zsh, fish) keeps it. An account set `cli: false` keeps
the real shell; an account that stops being an administrator gets it back.
Accounts that are not administrators are not touched.
"""

import logging
import pwd
from pathlib import Path
from typing import Optional

try:
    from freedomnas.engine import CommandTranslationError
except ImportError:  # running from the repository, not from the package
    from engine import CommandTranslationError  # type: ignore

logger = logging.getLogger("FreedomNAS.LoginShell")


def shells(engine) -> tuple:
    """(cli_shell, login_shell) from the profile, '' where the edition names none."""
    found = []
    for key in ("cli_shell", "login_shell"):
        try:
            found.append(engine.get_profile_value("users", key) or "")
        except CommandTranslationError:
            found.append("")
    return tuple(found)


def current(username: str) -> Optional[str]:
    try:
        return pwd.getpwnam(username).pw_shell
    except KeyError:
        return None


def wanted(engine, username: str, admin: bool, cli: bool = True) -> Optional[str]:
    """The shell the account should have, or None when it is to be left as it is."""
    cli_shell, login_shell = shells(engine)
    have = current(username)
    if not cli_shell or not login_shell or have is None:
        return None
    if admin and cli:
        return cli_shell if have in (login_shell, cli_shell) and Path(cli_shell).exists() else None
    if have == cli_shell:
        return login_shell
    return None


def ensure(engine, username: str, admin: bool, cli: bool = True) -> Optional[str]:
    """Give the account the shell it should have; the new shell, or None when nothing changed."""
    want = wanted(engine, username, admin, cli)
    if want is None or want == current(username):
        return None
    cli_shell, _ = shells(engine)
    if want == cli_shell:
        engine.execute("users", "shell_register", shell=want)
    engine.execute("users", "shell_set", username=username, shell=want)
    logger.info("Login shell of %s: %s", username, want)
    return want
