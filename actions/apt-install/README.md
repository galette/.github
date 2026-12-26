# Install system packages

Installs apt packages on a GitHub hosted runner.

```yaml
- uses: galette/.github/actions/apt-install@main
  with:
    packages: gettext
```

| Input | Description |
|-------|-------------|
| `packages` | Names of the packages to install, separated with spaces |

## Why not a plain `apt-get install`?

The runner image ships the Microsoft package repository, and `packages.microsoft.com`
answers `403 Forbidden` now and then. `apt-get update` then fails, and the job with it,
while nothing is installed from that repository.

The action therefore:

1. sets aside the source files of `/etc/apt/sources.list.d/` that point to
   `packages.microsoft.com` (renamed with a `.disabled` suffix, which apt ignores);
2. stops there when the packages are already installed;
3. otherwise runs `apt-get update` then `apt-get install`, up to three times.

The first point is done in any case, and holds for the rest of the job: later
`apt-get update` calls, from another step or from a tool such as
`playwright install --with-deps`, do not read that repository either.

A job that installs something from the Microsoft repository must not use this action.

## From another composite action

The other actions of this repository call the script itself, to run the one of their own ref:

```yaml
- shell: bash
  env:
    APT_INSTALL: ${{ github.action_path }}/../apt-install/apt-install.sh
  run: |
    "$APT_INSTALL" gettext
```
