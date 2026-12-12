# .github

Shared GitHub configuration of the Galette organization.

## Composite actions

- [`actions/build-galette`](actions/build-galette/README.md): install Galette core with its dependencies and built assets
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
```

| Input | Default | Description |
|-------|---------|-------------|
| `plugin` | repository name | Plugin directory name |
| `galette-ref` | `develop` | Galette core branch or tag to test against |
| `php-version` | `8.5` | PHP version |
| `check-url` | | Path that must not answer 404 once the server is up |

The calling job sets the token permissions: the workflow runs code of the tested branch
and needs nothing more than reading the repository.

What the plugin provides:

- its specs in `tests/e2e/specs/*.spec.ts`; Galette fixtures and helpers are imported with the
  `@e2e/` alias, see `tests/e2e/README.md` in Galette core;
- its JavaScript, built by `npm run build` when `package.json` has such a script;
- optionally a `tests/e2e/setup.sh`, run with bash from the plugin directory after the
  database is installed and before the fixtures are seeded, with `GALETTE_PATH` set to core.

## Scheduled workflows

### Roadmap to Fider

[`.github/workflows/sync-fider.yml`](.github/workflows/sync-fider.yml) runs
[`bin/sync_fider.py`](bin/sync_fider.py) every day. A card of the
[roadmap](https://github.com/orgs/galette/projects/5) is linked to a post of
[Fider](https://ideas.galette.eu/) by its `Fider` field (post number or URL), filled in by
hand. The post status then follows the card, so that its voters are notified:

| Roadmap | Fider |
|---------|-------|
| Idea, Planned, On hold | `planned` |
| In progress | `started` |
| Done, Released | `completed` |

Declined and duplicate posts are left alone. When a card is Released, an
"Available in Galette X" comment is posted once. Nothing goes from Fider to the roadmap.

It needs the `ROADMAP_TOKEN` secret (fine-grained, organization "Projects: read-only"),
the `FIDER_API_KEY` secret (Fider administrator) and the `FIDER_URL` variable. Run it by
hand with the `dry-run` input to see what would change.
