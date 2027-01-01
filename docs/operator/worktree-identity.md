# Commit identity and `make worktree-merge`

Every commit that reaches `main` must be authored **and** committed by one
operator identity — the one your installation declares (see "Declaring the
identity" below).

Author and committer are two separate slots. `git commit` writes both from
whatever identity the process sees; **`git rebase` rewrites only the
committer**, preserving the author from the original commit. That asymmetry is
how four commits landed on `main` on 2027-01-01 (`507121c2..964c5bc0`)
correctly authored by the operator but committed by the machine's default
identity.

## Declaring the identity

The guard never hardcodes an address: this repo is public, and a real operator
address in a committed file is what the merge scrubber refuses to publish.
Declare it once, either way:

```bash
# environment — covers this command and everything it starts
export MO_IDENTITY_NAME='<operator name>'
export MO_IDENTITY_EMAIL='<operator email>'

# or locally, never committed
git config mo.identity.name  '<operator name>'
git config mo.identity.email '<operator email>'
```

With neither set, the guard prints `no operator identity declared … check
skipped` and does not block. It cannot enforce an identity nobody stated.

## Set the identity for the whole merge, not just the commit

`make worktree-merge` fetches, **rebases onto `origin/main`**, runs the green
gate, then pushes. The rebase re-creates every commit in the range, so the
identity must be exported around the entire command:

```bash
export GIT_AUTHOR_NAME='<operator name>'
export GIT_AUTHOR_EMAIL='<operator email>'
export GIT_COMMITTER_NAME='<operator name>'
export GIT_COMMITTER_EMAIL='<operator email>'

make worktree-merge SLUG=<slug>
```

Setting them only for your `git commit` is not enough: the merge's rebase runs
as a separate process and re-stamps the committer from what *it* inherits.

Do **not** edit `git config` to fix a landed commit, and do **not** rewrite
published history to repair one.

## The guard

Immediately before `git push origin HEAD:main` — after the rebase, so the range
is final — the driver enumerates `origin/main..HEAD`, which is exactly what the
push sends. If any commit's author or committer is not the declared identity,
the whole push is refused:

- nothing is pushed (no partial push),
- nothing is rewritten or re-signed,
- the operator sees which commits are wrong and the exports that fix it.

The check is local and free; it makes no model call. It looks only at the push
range, so it never blocks on commits already on `main`.

`MO_SKIP_IDENTITY_GUARD=1` waives it. That exists for a historical range that
cannot be corrected forward-only, and it should be rare and deliberate.

## Verifying a commit by hand

```bash
git log --format='%h %G? %an <%ae> | %cn <%ce>' -1
```

`%G?` reports `N` when the commit is unsigned **or** when no signer is
configured to verify against — a signed commit also shows `N` unless
`gpg.ssh.allowedSignersFile` is set for the checkout. Check for the signature
itself before concluding anything:

```bash
git cat-file -p HEAD | grep '^gpgsig'
```
