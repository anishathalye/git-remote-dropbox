# Design

Many things are designed the way they are in order to have the same semantics
and guarantees as a regular Git remote *without running any special code on the
server side*.

git-remote-dropbox is a [Git remote helper][gitremote-helper].

To support all Git operations, we need to support one capability for pushing
and one capability for fetching. For our use case, the best way to do this is
to implement the `push` and `fetch` capabilities. Alternatives are better
suited for interacting with foreign version control systems.

## Repository Layout

We store repository data on Dropbox in a similar way to how Git stores data on
disk. In particular, we store [references][git-references] and [loose
objects][git-objects], which make up all information that needs to be stored on
the server. The repository folder layout looks almost identical to a bare Git
repository.

### References

References are stored in `refs` (relative to the repository root). The format
of references is identical to how Git stores references in the `.git`
directory. For example, the `master` ref would be stored in
`refs/heads/master`, and the file would contain the SHA1 hash corresponding to
the commit that the master branch points to.

### Symbolic References

Symbolic references are stored in the repository root. The format of the
symbolic refs is identical to how Git stores symbolic refs in the `.git`
directory. For example, `HEAD` would be stored in `HEAD`, and if it is pointing
to `refs/heads/master`, the file would contain `ref: refs/heads/master`.

### Objects

Objects are stored in `objects` (relative to the repository root). The path and
file name of objects is identical to how Git stores loose objects in the `.git`
directory. For example, an object with the hash
`5f1594aa9545fab32ae35276cb03002f29ce9b79` would be stored in
`objects/5f/1594aa9545fab32ae35276cb03002f29ce9b79`.

The files may not actually be identical on disk due to differences in DEFLATE
compression, but in fact, if the files are copied as-is into a local Git
repository, Git will recognize the files as valid.

git-remote-dropbox stores all objects as loose objects - it does not pack
objects. This means that we do not perform delta compression. In addition, we
do not perform garbage collection of dangling objects.

## Push

To push a ref, we need to ensure that the server has all objects reachable from
the ref, and we need to update the ref in a safe way such that concurrent
operations don't cause problems.

### Objects

We can use the `git rev-list --objects <ref>` command to get all the objects
reachable from `ref`. We could just upload all of these, but that would be a
lot of unnecessary work, equivalent to uploading the entire repository for
every push.

Instead, we can figure out exactly what objects the server is missing, and then
we can upload only those objects. We can get a list of refs present on the
server, and then we can compute which objects the server is missing by using
`git rev-list --objects <ref> ^<exclude>`, where `exclude` is a ref present on
the server. We can do this with multiple exclusions too.

Once we have the list of objects that the server is missing, we can upload them
all. Because objects are content-addressed, we don't need to worry about
conflicts.

### Refs

Pushing the ref itself is slightly more complicated. Once all the objects are
present, we need to update the remote ref atomically. First, we check if we're
performing a fast-forward, and then we perform a compare-and-swap operation. If
there are any concurrent changes, we require the user to fetch before
continuing, maintaining safety.

We can perform a compare-and-swap operation in Dropbox by using the "update"
write mode with a specific revision number.

If we're doing a force push, the process is simpler - we can just overwrite the
ref with the new value.

If we're deleting a branch, we make sure that we're not deleting the default
branch before deleting the ref.

### Symbolic refs

The symbolic ref `HEAD` is set upon repository creation.

## Fetch

For fetching remote refs, we could just fetch everything from the `objects`
directory. However, that would be really slow because of all the unnecessary
work involved, especially when fetching small changes.

Instead, we fetch refs by recursively downloading all of the objects reachable
from the object pointed to by the ref, terminating branches of the recursion
when we reach objects that we already have locally, provided that we have the
full history from that point on.

## Git LFS

[Git LFS][git-lfs] is a separate protocol from the one described above: it's
implemented as a `git-lfs` client that intercepts large files via smudge/clean
filters and transfers them out-of-band, normally by talking to an HTTP LFS
server (discovered via the remote's URL, or via SSH for `git@host:path`-style
remotes). Since a `dropbox://` URL isn't an HTTP or SSH endpoint, `git-lfs`
has no idea how to reach it on its own, and the git remote helper protocol
above doesn't give it a way to.

Git LFS supports plugging in a ["custom transfer agent"][lfs-custom-transfer],
an external program `git-lfs` talks to over stdin/stdout instead of an HTTP
API, using newline-delimited JSON messages (`init`, `upload`, `download`,
`terminate`, plus `progress`/`complete` replies). Normally, `git-lfs` still
asks a real server (via its usual batch API) which transfer agent to use and
for upload/download "actions" (e.g. signed URLs) to hand to the agent. Since
Dropbox isn't such a server, we instead use a "standalone" custom transfer
agent (`lfs.standalonetransferagent`), which skips the batch API call
entirely; in this mode `git-lfs` never learns the LFS object's storage
location from a server response (the `action` field of every transfer request
is `null`), so the transfer agent has to work out where to store/retrieve
objects on its own, based only on the oid it's given and the name of the git
remote passed in the `init` event.

`git-lfs-dropbox-agent` (the executable registered as the custom transfer
agent's `path`) resolves that remote name to a Dropbox path and token the same
way the regular remote helper does (see [Repository
Layout](#repository-layout)), and stores LFS objects at
`lfs/objects/<oid[0:2]>/<oid[2:4]>/<oid>`, relative to the repository root.
This mirrors both the sharding this project already uses for git objects and
the sharding Git LFS itself uses for its local object cache, so the layout
should look familiar either way.

A few consequences of standalone mode and of Dropbox not being a real LFS
server:

- **Every clone needs local setup.** Git LFS deliberately restricts which
  settings can come from a repository-tracked `.lfsconfig` file, for security
  reasons (a `.lfsconfig` that could set `lfs.standalonetransferagent` or
  `lfs.customtransfer.<name>.path` would let a malicious repository run an
  arbitrary program on anyone who clones it). Both of those settings are
  required to enable a standalone custom transfer agent, so this can't be
  automated via a committed file; each clone runs `git dropbox lfs-enable`
  once to write the equivalent settings into its local, untracked git config.
- **No dedup check via a server, so we do our own.** With a real LFS server,
  the batch API tells the client which objects the server is already missing,
  so it doesn't re-upload objects that are already present. A standalone
  transfer agent has no such API to ask, and `git-lfs` will request an upload
  for every object it thinks needs pushing, regardless of what's already on
  the remote (this matters, for instance, the first time a second machine
  pushes objects that a first machine already pushed). To avoid uselessly
  re-uploading potentially large files, the transfer agent checks for an
  existing object of the right size at the destination path before uploading,
  and skips the upload if it matches.
- **Chunked upload/download for large files, without buffering them in
  memory.** Unlike loose git objects, LFS-tracked files are often large,
  sometimes many gigabytes. The transfer agent streams files to/from disk in
  bounded chunks using the same Dropbox upload-session (start/append/finish)
  mechanism the regular push path uses for objects over `CHUNK_SIZE`, and
  streams downloads to a temporary file via `iter_content` rather than
  buffering the whole response body.
- **No file locking support.** Git LFS's [locking API][lfs-locking] is a
  separate, HTTP-based protocol that custom transfer agents don't participate
  in at all; there's no server here to implement it against. `git dropbox
  lfs-enable` sets `lfs.locksverify false` for the remote so that pushes don't
  warn about it.
- **No "verify" actions.** These are only used to notify a server-side system
  after a real HTTP upload completes; standalone transfer agents are never
  asked to handle them, so there's nothing to implement here either.
- **Concurrency is `git-lfs`'s job, not ours.** By default
  (`lfs.customtransfer.<name>.concurrent`, true unless overridden),
  `git-lfs` runs multiple independent instances of the transfer agent process
  in parallel (up to `lfs.concurrenttransfers`) to transfer multiple objects
  at once, each with its own private stdin/stdout pipe. Within a single
  process, the protocol is strictly serial: a transfer request is always
  fully handled (including a `complete` reply) before the next one arrives on
  that process's stdin. This means the transfer agent itself doesn't need any
  internal thread pool for cross-object parallelism, unlike the push/fetch
  path above.

[git-lfs]: https://git-lfs.com/
[lfs-custom-transfer]: https://github.com/git-lfs/git-lfs/blob/main/docs/custom-transfers.md
[lfs-locking]: https://github.com/git-lfs/git-lfs/blob/main/docs/man/git-lfs-lock.adoc

[gitremote-helper]: https://www.kernel.org/pub/software/scm/git/docs/gitremote-helpers.html
[git-objects]: https://git-scm.com/book/en/v2/Git-Internals-Git-Objects
[git-references]: https://git-scm.com/book/en/v2/Git-Internals-Git-References
