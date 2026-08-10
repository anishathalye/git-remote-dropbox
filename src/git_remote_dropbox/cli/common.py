import os
import sys
from typing import NoReturn, Tuple
from urllib.parse import urlparse

import dropbox  # type: ignore

from git_remote_dropbox.helper import Helper
from git_remote_dropbox.util import (
    Config,
    DropboxUrlError,
    LongLivedToken,
    Token,
    stderr,
)


def error(msg: str) -> NoReturn:
    stderr(f"error: {msg}\n")
    sys.exit(1)


def get_config() -> Config:
    config_files = [
        os.path.join(
            os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config")),
            "git",
            "git-remote-dropbox.json",
        ),
        os.path.expanduser("~/.git-remote-dropbox.json"),
    ]
    for path in config_files:
        if os.path.exists(path):
            return Config(path)
    path = config_files[0]
    os.makedirs(os.path.dirname(path), exist_ok=True)
    return Config(path, create=True)


def check_connection(dbx: dropbox.Dropbox) -> None:
    dbx.users_get_current_account()


def get_token_and_path(url: str) -> Tuple[Token, str]:
    """
    Parse a dropbox:// URL and return a connected Token and the repository path.

    URLs must be formatted as:
        dropbox:///path/to/repo
        dropbox://username@/path/to/repo
        dropbox://:token@/path/to/repo

    Raise DropboxUrlError if the URL is malformed, or if there is no valid,
    working access token available for it.
    """
    parsed = urlparse(url)
    if parsed.scheme != "dropbox":
        msg = 'URL must start with the "dropbox://" scheme'
        raise DropboxUrlError(msg)
    if parsed.netloc:
        if not parsed.username and not parsed.password:
            # user probably put in something like "dropbox://path/to/repo"
            # missing the third "/"
            msg = 'URL with no username or token must start with "dropbox:///"'
            raise DropboxUrlError(msg)
        if parsed.username and parsed.password:
            # user supplied both username and token
            msg = "URL must not specify both username and token"
            raise DropboxUrlError(msg)
    path = parsed.path.lower()  # dropbox is case insensitive, so we must canonicalize
    if path.endswith("/"):
        msg = "URL path must not have trailing slash"
        raise DropboxUrlError(msg)

    config = get_config()
    token: Token
    if parsed.password:
        token = LongLivedToken(parsed.password)
    elif parsed.username:
        t = config.get_named_token(parsed.username)
        if not t:
            msg = f"you must log in first with 'git dropbox login {parsed.username}'"
            raise DropboxUrlError(msg)
        token = t
    else:
        t = config.get_default_token()
        if not t:
            msg = "you must log in first with 'git dropbox login'"
            raise DropboxUrlError(msg)
        token = t
    try:
        check_connection(token.connect())
    except dropbox.exceptions.DropboxException as e:
        if parsed.password:
            msg = "invalid inline legacy access token, try switching to short-lived access tokens with 'git dropbox login'"
            raise DropboxUrlError(msg) from e
        if parsed.username:
            msg = f"invalid access token, try logging in again with 'git dropbox login {parsed.username}'"
            raise DropboxUrlError(msg) from e
        msg = "invalid access token, try logging in again with 'git dropbox login'"
        raise DropboxUrlError(msg) from e

    return token, path


def get_helper(url: str) -> Helper:
    """
    Return a Helper configured to point at the given URL.

    URLs must be formatted as:
        dropbox:///path/to/repo
        dropbox://username@/path/to/repo
        dropbox://:token@/path/to/repo
    """
    try:
        token, path = get_token_and_path(url)
    except DropboxUrlError as e:
        error(str(e))
    return Helper(token, path)
