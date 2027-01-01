# .github

Shared GitHub configuration of the Galette organization.

## Composite actions

- [`actions/apt-install`](actions/apt-install/README.md): install system packages, whatever the Microsoft repository of the runner answers
- [`actions/build-galette`](actions/build-galette/README.md): install Galette core with its dependencies and built assets
- [`actions/build-release`](actions/build-release/README.md): build, check and attest a Galette core archive, for a tag or a nightly
- [`actions/matrix-generator`](actions/matrix-generator/): PHP and database matrices of the CI jobs
- [`actions/release-plugin`](actions/release-plugin/README.md): build and publish a plugin release
- [`actions/toot`](actions/toot/README.md): announce on Mastodon

## Reusable workflows

### Plugin E2E tests

[`.github/workflows/plugin-e2e.yml`](.github/workflows/plugin-e2e.yml) runs the Playwright
specs of a plugin against Galette core: PostgreSQL and Mailpit services, a fresh install,
the plugin database, the E2E fixtures (core ones and the plugin `Fixtures` class), then the
`plugins-chromium` project of core `playwright.config.ts`.

```yaml
jobs:
  e2e:
    permissions:
      contents: read
    uses: galette/.github/.github/workflows/plugin-e2e.yml@main
    with:
      galette-ref: master
      dockerhub-username: ${{ vars.DOCKERHUB_USERNAME }}
    secrets:
      DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}
```

| Input | Default | Description |
|-------|---------|-------------|
| `plugin` | repository name | Plugin directory name |
| `galette-ref` | `develop` | Galette core branch or tag to test against |
| `php-version` | `8.5` | PHP version |
| `check-url` | | Path that must not answer 404 once the server is up |
| `dockerhub-username` | | Docker Hub user to pull service images with |

The calling job sets the token permissions: the workflow runs code of the tested branch
and needs nothing more than reading the repository.

What the plugin provides:

- its specs in `tests/e2e/specs/*.spec.ts`; Galette fixtures and helpers are imported with the
  `@e2e/` alias, see `tests/e2e/README.md` in Galette core;
- its JavaScript, built by `npm run build` when `package.json` has such a script;
- optionally a `tests/e2e/setup.sh`, run with bash from the plugin directory after the
  database is installed and before the fixtures are seeded, with `GALETTE_PATH` set to core.

### Plugin lint

[`.github/workflows/plugin-lint.yml`](.github/workflows/plugin-lint.yml) checks a plugin with
the tools and rules of Galette core: PHP_CodeSniffer, php-cs-fixer, Rector, Twig CS, PHPStan
and the files headers on the lowest and highest supported PHP versions, then ESLint and the
build of its JavaScript.

```yaml
jobs:
  lint:
    permissions:
      contents: read
    uses: galette/.github/.github/workflows/plugin-lint.yml@main
    with:
      project-name: Galette Events plugin
      start-year: '2018'
```

| Input | Default | Description |
|-------|---------|-------------|
| `plugin` | repository name | Plugin directory name |
| `galette-ref` | `develop` | Galette core branch or tag to check against |
| `project-name` | | Project name of the files headers |
| `start-year` | | First year of the files headers copyright |
| `project-url` | | Project URL of the files headers, when it is not the Galette one |

The plugin `.php-cs-fixer.dist.php` and `phpstan.neon` include the core ones, see
"Code quality" in `galette/docs/PLUGINS.md` of Galette core; PHP_CodeSniffer, Rector and
ESLint need no plugin configuration. Dependencies of a plugin `composer.json` are installed
before the checks; JavaScript is built by `npm run build` when `package.json` has such a script.

### Plugin tests

[`.github/workflows/plugin-tests.yml`](.github/workflows/plugin-tests.yml) runs the PHPUnit
tests of a plugin on the Galette core PHP versions and databases matrix (only the always run
jobs on pull requests), and tests its database upgrade from the previous release tag.

```yaml
jobs:
  tests:
    permissions:
      contents: read
    uses: galette/.github/.github/workflows/plugin-tests.yml@main
    with:
      tests-path: tests/GaletteEvents/
      dockerhub-username: ${{ vars.DOCKERHUB_USERNAME }}
    secrets:
      CODECOV_TOKEN: ${{ secrets.CODECOV_TOKEN }}
      DOCKERHUB_TOKEN: ${{ secrets.DOCKERHUB_TOKEN }}
```

| Input | Default | Description |
|-------|---------|-------------|
| `plugin` | repository name | Plugin directory name |
| `galette-ref` | `develop` | Galette core branch or tag to test against |
| `tests-path` | | PHPUnit tests directory |
| `upgrade` | `true` | Test the database upgrade from the previous release |
| `before-tests` | | Shell commands run from the plugin directory right before PHPUnit |
| `dockerhub-username` | | Docker Hub user to pull service images with |

Tests use the plugin `tests/TestsBootstrap.php`. The plugin tables are installed when it has a
`scripts/` directory, otherwise it is only enabled. With a `CODECOV_TOKEN` secret, the coverage
job of the matrix sends the coverage of the plugin `lib/` to Codecov; without it (pull requests
from forks for example), no coverage is computed.

### Extract strings

[`.github/workflows/extract-strings.yml`](.github/workflows/extract-strings.yml) extracts the
translatable strings of Galette core or of a plugin with `bin/console dev:extract` of core.
When strings have changed, the bot pushes the POT file and the en_US one to the
`bot/extract-strings` branch, and opens a pull request; an open one is updated. A review
is requested each time. Nothing happens when only references (file names and lines) have changed.

```yaml
on:
  schedule:
    - cron: '17 5 * * 1'
  workflow_dispatch:

jobs:
  extract:
    if: github.repository_owner == 'galette-plugins' && github.ref == 'refs/heads/develop'
    permissions:
      contents: read
    uses: galette/.github/.github/workflows/extract-strings.yml@main
    with:
      bot-client-id: ${{ vars.GALETTE_BOT_CLIENT_ID }}
    secrets:
      BOT_PRIVATE_KEY: ${{ secrets.GALETTE_BOT_PRIVATE_KEY }}
```

| Input | Default | Description |
|-------|---------|-------------|
| `plugin` | repository name | Plugin directory name; unused for Galette core |
| `galette-ref` | `develop` | Galette core branch or tag to extract with |
| `base` | `develop` | Branch strings are extracted from, and the pull request is opened against |
| `reviewer` | `trasher` | GitHub user asked to review the pull request |
| `bot-client-id` | | Client ID of the GitHub App that pushes the branch and opens the pull request |

The `BOT_PRIVATE_KEY` secret is the private key of that GitHub App, which must be installed on
the repository with write access to contents and pull requests. The token of the workflow itself
only reads the repository.

### Service images

Both test workflows pull their database image from Docker Hub, logged in with
`dockerhub-username` and the `DOCKERHUB_TOKEN` secret: anonymous pulls hit the rate limits
on the shared runner IPs. Without a user, and on pull requests from forks, which get no
secrets, images come from `mirror.gcr.io`, the Docker Hub mirror of Google.

## Scheduled workflows

### Fider and issues

[`.github/workflows/sync-fider.yml`](.github/workflows/sync-fider.yml) runs
[`bin/sync_fider.py`](bin/sync_fider.py) every day. Ideas are posted and voted on
[Fider](https://ideas.galette.eu/), and managed as issues of galette/galette only:

- a post that is still open and has no issue gets one, of type Feature, whose body holds
  the post URL: that URL is the link between both;
- the votes of the post are copied to the `Votes` issue field;
- the post status follows the issue, so that its voters are notified:

| Issue | Fider |
|-------|-------|
| open, no milestone | `open` |
| open, with a milestone | `planned` |
| open, In progress on the [roadmap](https://github.com/orgs/galette/projects/5) | `started` |
| closed as completed | `completed` |
| closed as not planned | `declined` |

An idea nobody supported is closed: when its post is still `open`, more than a year
old with no vote but its author's, and its issue has no milestone, is not In
progress and is more than 30 days old, the issue is closed as not planned and the post declined with a note saying
why. Declined and duplicate posts are left alone. When the milestone of a completed issue is
released, an "Available in Galette X" comment is posted once.

It writes as the "Galette Bot" GitHub App ("Issues: read and write" on galette/galette,
organization "Projects: read-only"), from the `GALETTE_BOT_CLIENT_ID` variable and the
`GALETTE_BOT_PRIVATE_KEY` secret. It also needs the `FIDER_API_KEY` secret (Fider
administrator), the `FIDER_URL` variable and, optionally, `VOTES_FIELD_ID`. Run it by
hand with the `dry-run` input to see what would change.

### Merge Weblate pull request

[`.github/workflows/weblate-merge.yml`](.github/workflows/weblate-merge.yml) approves and
merges a pull request of Weblate, with a GitHub App, when:

- it comes from Weblate and from its own branch, and only holds PO files;
- they all compile, with `msgfmt --check` and the format flags of the POT file;
- the headers that decide how they are read have not changed, and the base branch has not changed them meanwhile;
- no translation adds a link or HTML its source string does not have;
- no translation holds characters escaped by a spreadsheet, like `_x000D_`;
- it stays under the limits of new, changed, and "to check" translations.

Otherwise it is left open and a mail is sent, once per state: the state is kept in a comment
of the pull request, that always tells about the last commit. The subject of these mails starts with `[Galette Weblate]`.

Call it on `pull_request_target`, and never check out the pull request there: its files are
read as data, and only the checked commit is merged. The rules of the branch still apply.
The checks these rules require are waited for, 20 minutes at most; others are not.
It only tells what it would do unless `dry-run` is set to `false`.

The rules of the branch must dismiss stale approvals on push: the approval of the bot is
never withdrawn otherwise. Anything like a domain name is taken for a link, some
abbreviations and file names included ("p.ex.", "dd.mm.yyyy"): these are left to a human.

[`.github/workflows/weblate-watch.yml`](.github/workflows/weblate-watch.yml), to be scheduled,
mails about the pull requests left open without any verdict on their last commit, and about
those the base branch fails since they were merged.

See `weblate-merge.yml` and `weblate-watch.yml` in Galette core for the calling workflows.
