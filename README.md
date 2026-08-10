# git-remote-dropbox [![Build Status](https://github.com/anishathalye/git-remote-dropbox/actions/workflows/ci.yml/badge.svg)](https://github.com/anishathalye/git-remote-dropbox/actions/workflows/ci.yml) [![pypi](https://img.shields.io/pypi/v/git-remote-dropbox.svg)](https://pypi.org/pypi/git-remote-dropbox/)

git-remote-dropbox is a transparent bidirectional bridge between Git and
Dropbox. It lets you use a Dropbox folder or a shared folder as a Git remote!

---

This Git remote helper makes Dropbox act like a _true Git remote_. It maintains
_all guarantees_ that are provided by a traditional Git remote while using
Dropbox as a backing store. This means that it works correctly even when there
are multiple people operating on the repository at once, making it possible to
use a Dropbox shared folder as a Git remote for collaboration.

Once the helper is installed, using it is as simple as adding a remote like
`dropbox:///path/to/repo`.

To clone repositories in folders or shared folders mounted in your Dropbox, you
can run:

```bash
git clone "dropbox:///path/to/repo"
```

To add a remote to an existing local repository, you can run:

```bash
git remote add origin "dropbox:///path/to/repo"
```

The repository directory will be created automatically the first time you push.

After adding the remote, you can treat it just like a regular Git remote. The
Dropbox-backed remote supports all operations that regular remotes support, and
it provides identical guarantees in terms of atomicity even when there are
concurrent operations, even when using a shared folder.

## Setup

### Install git-remote-dropbox

1. Prerequisites:
   1. [`uv`](https://docs.astral.sh/uv/) (or other tool like `pip`)
   2. `git`
2. Install this package with `uv tool install git-remote-dropbox`. Use `which git-remote-dropbox` to make sure it's available via `$PATH`.

### Log in to Dropbox

Run `git dropbox login` and follow the instructions to authenticate with OAuth
and log in to your Dropbox account.

If you'd like to scope the access to an [app
folder](https://help.dropbox.com/integrations/third-party-apps), you can run
`git dropbox login --app-folder`. With this setup, paths will be rooted in a
"git-remote-dropbox-repos" [app folder in your Dropbox
account](https://www.dropbox.com/home/Apps). Note that app folders [**cannot be
shared**](https://community.dropbox.com/en/discussion/38534/sharing-of-folders-inside-the-apps-folder).

## Sharing

The above gives you a way to create a Git repository on Dropbox and use it from multiple machines that you own. In other words, it's a convenient way to share a remote with your laptop and your desktop.

If you want to share with other people, you should explicitly share (e.g. via the Dropbox website) the root folder of the repo with your collaborators. Then they should also install git-remote-dropbox and log in *with their own account*.

## Multiple Accounts

git-remote-dropbox supports using multiple Dropbox accounts. You can have named
accounts with `git dropbox login <username>`. **These usernames are unrelated
to your Dropbox login; you can choose whatever names you want to organize your
accounts, e.g. "work".**

You can tell git-remote-dropbox to use a particular account by setting the git
remote URL appropriately, specifying a username like:
`dropbox://username@/path/to/repo`.

## Repository Manager

In addition to the git remote helper, git-remote-dropbox comes with an
additional tool to manage your logins and repositories on Dropbox. This tool
can be invoked as `git dropbox`.

The tool supports the following commands:

- `git dropbox login [username]`: log in, either with the default account (no
  need to specify a username in remote), or with an alias (for multi-account
  support)
- `git dropbox logout [username]`: log out
- `git dropbox show-logins`: list logged-in accounts
- `git dropbox set-head <remote> <branch>`: set default branch on the remote
- `git dropbox lfs-enable [remote]`: configure Git LFS to store objects on
  Dropbox for the given remote (default: `origin`); see [Git LFS](#git-lfs)
- `git dropbox version`: show version

## Git LFS

git-remote-dropbox can store [Git LFS](https://git-lfs.com/) objects on
Dropbox too, alongside the rest of the repository. This is implemented as a
Git LFS ["standalone custom transfer
agent"](https://github.com/git-lfs/git-lfs/blob/main/docs/custom-transfers.md),
since Dropbox isn't a Git LFS server.

To use it:

1. Install [`git-lfs`](https://git-lfs.com/) itself, and run `git lfs install`
   once, if you haven't already.
2. If you're cloning a repository that already has LFS-tracked files, Git LFS
   will try (and fail) to download them during checkout, since it doesn't yet
   know to use git-remote-dropbox for that. Avoid this by skipping the
   automatic download on the initial clone:

   ```bash
   GIT_LFS_SKIP_SMUDGE=1 git clone "dropbox:///path/to/repo"
   ```

   (If you're adding LFS to a repository you already have cloned, or the
   repository has no LFS files yet, you can skip this step.)
3. In each local clone that should push/pull LFS objects to Dropbox, run:

   ```bash
   git dropbox lfs-enable [remote]
   ```

   (`remote` defaults to `origin`.) This configures Git LFS, for this remote,
   to transfer objects using git-remote-dropbox instead of trying (and
   failing) to talk to an LFS server.
4. If you skipped the automatic download in step 2, fetch the actual file
   contents now with `git lfs pull`.
5. Use `git lfs track`, `git add`, `git commit`, `git push`, and `git pull` as
   usual.

**You need to run `git dropbox lfs-enable` again after every fresh clone.**
Git LFS deliberately does not allow this kind of setting (which program to run
for transfers) to come from a repository-tracked `.lfsconfig` file, since that
would let a malicious repository run an arbitrary program on anyone who clones
it. The setting has to come from local, untracked configuration, so there's no
way around a one-time setup step per clone. `git dropbox lfs-enable` just runs
a couple of `git config` commands for you; see its output for exactly what it
sets.

LFS objects are stored under `lfs/objects/` in the repository, sharded the
same way Git LFS shards its own local object cache. Because there's no LFS
server, [file locking](https://github.com/git-lfs/git-lfs/blob/main/docs/man/git-lfs-lock.adoc)
isn't supported (`git dropbox lfs-enable` disables lock verification on push
so you don't see warnings about it).

## Notes

- Do not directly interact with Git repositories in your Dropbox folder -always
  use git-remote-dropbox. If you're using the Dropbox client to sync files,
  it's a good idea to use [selective
  sync](https://help.dropbox.com/installs-integrations/sync-uploads/selective-sync-overview)
  and disable syncing of the folder containing the repository to avoid any
  unexpected conflicts, just in case.

- git-remote-dropbox does not use the Dropbox desktop client - it uses the API
  directly. It does not require that the desktop client is installed.

- The remote helper does not support shallow cloning.

- Cloning a repository or fetching a lot of objects produces lots of loose
  objects. To save space in the local repository, run `git gc --aggressive`.

- If the remote HEAD (default branch on the remote) is not set, after cloning a
  repository from Dropbox, Git will not automatically check out a branch. To
  check out a branch, run `git checkout <branch>`. To set the default branch on
  the remote, use the [`git dropbox`](#repository-manager) command.

## FAQ

**Why shouldn't I keep my Git repository in Dropbox and let the client sync
it?**

There seem to be a lot of articles on the Internet recommending this as a good
workflow. However, this is *not a good idea*! The desktop client is not aware
of how Git manages it's on-disk format, so if there are concurrent changes or
delays in syncing, it's possible to have conflicts that result in a corrupted
Git repository. This may be uncommon with the way the timing works out in the
single user case, but it's still not safe!

**Why shouldn't I keep a bare Git repository in a Dropbox shared folder, use it
as a folder-based Git remote, and sync it with the desktop client?**

There seem to be some articles on the Internet suggesting that this is a good
idea. It's not. Using the desktop client to sync a bare Git repository is not
safe. Concurrent changes or delays in syncing can result in a corrupted Git
repository.

**How can I access / recover my repository from Dropbox without using the
git-remote-dropbox helper?**

Because git-remote-dropbox uses an on-disk format that's compatible with Git,
accessing your repository without using the helper is easy:

1. Download the repository data (a directory containing the `objects` and
   `refs` directories) from Dropbox.
2. Make a new directory and initialize an empty Git repository in the
   directory.
3. Overwrite `.git/refs` and `.git/objects` in your newly initialized
   repository with the data downloaded from Dropbox (using a command like `rm
   -rf .git/{refs,objects} && cp -r /path/to/data/{refs,objects} .git/`).
4. Check out a branch (using a command like `git checkout -f master`).
5. Optionally, run `git gc --aggressive` to save disk space in your local
   repository.

**How do I use git-remote-dropbox from behind a proxy server?**

You can use git-remote-dropbox from behind a proxy server by setting the
`HTTP_PROXY` and `HTTPS_PROXY` environment variables. See
[here](http://docs.python-requests.org/en/latest/user/advanced/#proxies) for
more details.

**How do I use git-remote-dropbox with submodules?**

You can allow this by setting
[`protocol.dropbox.allow`](https://git-scm.com/docs/git-config#Documentation/git-config.txt-protocolltnamegtallow)
to `always`:

```bash
git config --global --add protocol.dropbox.allow always
```

## Design

To read about the design of git-remote-dropbox, see [DESIGN.md](DESIGN.md).
This could be especially useful if you're thinking about contributing to the
project.

## Contributing

Do you have ideas on how to improve git-remote-dropbox? Have a feature request,
bug report, or patch? Great! See [CONTRIBUTING.md](CONTRIBUTING.md) for
information on what you can do about that.

## License

Copyright (c) Anish Athalye. Released under the MIT License. See
[LICENSE.md](LICENSE.md) for details.
