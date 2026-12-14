# Build a Galette release

This composite GitHub Action builds the Galette core archive with `bin/release`, checks
it and attests it. It publishes nothing: the caller does, from the `archive` output.

- **tag** — `version` set: `galette-<version>.tar.bz2`, built from the annotated tag, whose
  `versions.inc.php` must declare that version;
- **nightly** — `version` empty: `galette-dev.tar.bz2`, built from the local `develop` branch.

The archive is checked, since `bin/release` may exit happily after a failed step: it must
hold `galette/vendor/autoload.php`, the built theme (`semantic.min.css`), the compiled
French translations, and declare itself as a release (`GALETTE_NIGHTLY` false and the right
`GALETTE_VERSION`) or as a nightly.

The attestation replaces the GPG signature: verify an archive with
`gh attestation verify galette-<version>.tar.bz2 --repo <owner>/<repo>`, the repository
whose workflow called the action.

## Inputs

| Input | Required | Default | Description |
|-------|----------|---------|-------------|
| `version` | No | `''` | Tag to build. Empty builds a nightly of `develop`. |
| `php-version` | No | `8.3` | PHP version used to install the Composer dependencies. |
| `attest` | No | `true` | Attach a signed build provenance attestation. |

## Outputs

| Output | Description |
|--------|-------------|
| `archive` | Absolute path to the built archive |
| `archive-name` | File name of the built archive |
| `version` | Version that was built, `dev` for a nightly |

## Usage

The Galette checkout is the caller's, at the workspace root. The job needs
`id-token: write`, `attestations: write` and `artifact-metadata: write` for the attestation.

### A tag

```yaml
- uses: actions/checkout@v7
  with:
    ref: ${{ github.ref }}
    persist-credentials: false

- id: build
  uses: galette/.github/actions/build-release@main
  with:
    version: ${{ github.ref_name }}
```

### A nightly

```yaml
# bin/release -n resolves the local develop branch, so it has to exist.
- uses: actions/checkout@v7
  with:
    repository: galette/galette
    ref: develop
    persist-credentials: false

- id: build
  uses: galette/.github/actions/build-release@main
```
