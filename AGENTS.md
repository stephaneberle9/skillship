# AGENTS.md

`skillship` is a Python CLI that resolves, locks and delivers curated subsets
("distros") of Agent Skills. The repo is also a Claude plugin marketplace
(`.claude-plugin/marketplace.json`) with one plugin, `plugins/skillship`, whose
skill drives the CLI and follows the [Agent Skills](https://agentskills.io)
format. `CLAUDE.md` imports this file, so every agent reads the same
instructions.

## Working in this repo

- **Setup, code quality, tests, releasing:** [CONTRIBUTING.md](CONTRIBUTING.md).
- **Before handing work over, run the checks** and fix what they report:
  `uv run prek run --all-files`, `uv run pytest` and
  `npx --yes markdownlint-cli2 "**/*.md"`. The prek run includes the plugin
  checks.
- **Never edit a file in `scripts/plugin-checks/`.** They are copies kept
  identical to their source, the `claude-plugin-knowledge` skill.
- **Keep the renders of the plugin description identical:** `plugin.json`,
  `marketplace.json` and the opening paragraph of `plugins/skillship/README.md`.
- **A change to what a delivery contains is documented in three places:** the
  root README, the `skillship` skill and a test.
- **Never bump the version or tag a release unasked.** Recipients pin a version
  in `distros/.skillship-version`.

## Synthetic content only

Tests, documentation and examples use synthetic skills and made-up recipient
names (ACME, `billing`, `ledger`). Never copy skills, profiles or recipient
names from a real source repository into this one.
