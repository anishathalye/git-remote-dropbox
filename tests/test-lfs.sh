#!/usr/bin/env bash

DEBUG=0

BASEDIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

cd $BASEDIR
source ./test-lib.sh

check_env
setup_env

section 'check git-lfs is available'
if ! command -v git-lfs >/dev/null 2>&1; then
    echo "error: git-lfs must be installed to run this test"
    exit 2
fi
ok

section 'setup'
mkdir repo1
cd repo1
git init >/dev/null
git lfs install --local >/dev/null
echo "*.bin filter=lfs diff=lfs merge=lfs -text" > .gitattributes
git add .gitattributes
git commit -m 'Track *.bin with LFS' >/dev/null
# a few hundred KB is enough to exercise a real transfer without slowing CI down
head -c 300000 /dev/urandom > big.bin
git add big.bin
git commit -m 'Add LFS file' >/dev/null
commit1=$(git rev-parse HEAD)
git remote add origin "dropbox://:${DROPBOX_TOKEN}@/${REPO_DIR}"
test_expect_success git-dropbox lfs-enable origin
ok

section 'push new repo with LFS object'
test_expect_success git push -u origin master
ok

section 'clone and pull LFS object'
cat >$HOME/.config/git/git-remote-dropbox.json <<EOF
{
    "default": "${DROPBOX_TOKEN}"
}
EOF
cd ..
test_expect_success env GIT_LFS_SKIP_SMUDGE=1 git clone "dropbox:///${REPO_DIR}" repo2
cd repo2
git lfs install --local >/dev/null
test_expect_success git-dropbox lfs-enable origin
test_expect_success git lfs pull
if [[ "$(git rev-parse HEAD)" != "$commit1" ]]; then
    fail "bad commit"
fi
if ! cmp -s big.bin ../repo1/big.bin; then
    fail "downloaded LFS content does not match what was pushed"
fi
ok

section 'push a second LFS object from the clone'
head -c 300000 /dev/urandom > second.bin
git add second.bin
git commit -m 'Add second LFS file' >/dev/null
commit2=$(git rev-parse HEAD)
test_expect_success git push
ok

section 'pull the second LFS object'
cd ../repo1
test_expect_success git pull
test_expect_success git lfs pull
if [[ "$(git rev-parse HEAD)" != "$commit2" ]]; then
    fail "bad commit"
fi
if ! cmp -s second.bin ../repo2/second.bin; then
    fail "downloaded LFS content does not match what was pushed"
fi
ok

section 'pushing content already present on the remote (from a different clone) is deduped'
# repo1 pushed big.bin's content originally; repo2 has only ever pulled it,
# never pushed it, so git-lfs in repo2 has no local record of having sent
# this oid to the remote and will still ask the transfer agent to upload it
# -- this is what exercises the agent's own dedup check (files_get_metadata),
# as opposed to git-lfs's own bookkeeping of what it has already pushed
cd ../repo2
cp big.bin dup.bin
git add dup.bin
git commit -m 'Add file with content already on the remote' >/dev/null
oid=$(git lfs ls-files -l dup.bin | awk '{print $1}')
remote_obj_path="${REPO_DIR}/lfs/objects/${oid:0:2}/${oid:2:2}/${oid}"
rev_before=$(python -c "
import dropbox, os
dbx = dropbox.Dropbox(os.environ['DROPBOX_TOKEN'])
print(dbx.files_get_metadata('/${remote_obj_path}').rev)
")
test_expect_success git push
rev_after=$(python -c "
import dropbox, os
dbx = dropbox.Dropbox(os.environ['DROPBOX_TOKEN'])
print(dbx.files_get_metadata('/${remote_obj_path}').rev)
")
if [[ "$rev_before" != "$rev_after" ]]; then
    fail "LFS object was re-uploaded even though identical content was already present on the remote (dedup did not trigger): rev $rev_before -> $rev_after"
fi
ok
