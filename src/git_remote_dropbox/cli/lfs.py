import subprocess
from typing import Tuple

from git_remote_dropbox import git
from git_remote_dropbox.cli.common import get_token_and_path
from git_remote_dropbox.lfs import FatalError, TransferAgent
from git_remote_dropbox.util import (
    DropboxUrlError,
    Token,
    stdout_to_binary,
)


def _resolve_remote(remote: str) -> Tuple[Token, str]:
    """
    Resolve the "remote" field of a Git LFS init event (a remote name, e.g.
    "origin", or occasionally already a URL) to a Token and repository path.
    """
    try:
        url = git.get_remote_url(remote)
    except subprocess.CalledProcessError:
        # `remote` might already be a URL rather than the name of a
        # configured remote
        url = remote
    try:
        return get_token_and_path(url)
    except DropboxUrlError as e:
        raise FatalError(str(e)) from e


def main() -> None:
    """
    Main entry point for git-lfs-dropbox-agent, a Git LFS standalone custom
    transfer agent. See 'git dropbox lfs-enable' for how to configure it.
    """
    # configure system
    stdout_to_binary()

    agent = TransferAgent(_resolve_remote)
    agent.run()
