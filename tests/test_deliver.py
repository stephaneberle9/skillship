"""`deliver` to a git target and `drift`, against local bare repositories.

The recipient repo starts with a commit of its own: a README and a marketplace
listing the recipient's plugin `theirs`. Commits are signed with a throwaway
SSH key through an isolated global git configuration.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest
from conftest import git, write_profile

from skillship.build import json_text
from skillship.cli import main
from skillship.config import forge_of
from skillship.deliver import content_hash, headline, inside
from skillship.errors import SkillshipError

GATE = """\
import pathlib, subprocess, sys
target, base = sys.argv[1:]
assert pathlib.Path("distros/skillship.yaml").is_file(), "the gate runs in the source repo"
import os
assert not [k for k in os.environ if k.startswith("DISTRO_")], "the gate gets no credentials"
subprocess.run(["git", "-C", target, "rev-parse", "--verify", base], check=True, capture_output=True)
bad = [p for p in pathlib.Path(target, "plugins").rglob("*") if p.is_file() and "FAIL-GATE" in p.read_text()]
sys.exit(1 if bad else 0)
"""

SETTINGS = f"""\
target-files:
  checks:
    gate: {Path(sys.executable).as_posix()} ci/checks/gate.py {{target}} {{base}}
    files:
      - from: ci/checks/
        to: checks/
        ownership: owned
        rename: {{readme.md: README.md}}
      - from: ci/github.yml
        to: .github/workflows/checks.yml
        when: {{forge: github}}
        ownership: seeded
      - from: ci/gitlab.yml
        to: .gitlab/ci/checks.yml
        when: {{forge: gitlab}}
        ownership: seeded
      - from: ci/hook
        to: .githooks/pre-commit
        mode: "755"
        ownership: seeded
"""

MERGED = "plugins/acme-billing"
KNOWLEDGE = f"{MERGED}/skills/invoice-knowledge/SKILL.md"


def commit(root: Path, message: str = "change") -> None:
    git(root, "add", "-A")
    git(root, "commit", "-q", "-m", message)


@pytest.fixture
def signing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An isolated global git config that signs every `-S` commit with a fresh SSH key."""
    key = tmp_path / "signing-key"
    subprocess.run(
        ["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True
    )
    config = tmp_path / "gitconfig"
    config.write_text(
        "[user]\n\tname = Test\n\temail = test@example.invalid\n"
        f"\tsigningkey = {key.as_posix()}\n"
        "[gpg]\n\tformat = ssh\n[init]\n\tdefaultBranch = main\n"
        "[core]\n\tautocrlf = false\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")


@pytest.fixture
def target(tmp_path: Path, signing: None) -> Path:
    """A bare recipient repo with one commit of the recipient's own."""
    work = tmp_path / "recipient"
    files = {
        "README.md": "# ACME plugins\n",
        ".claude-plugin/marketplace.json": json.dumps(
            {
                "name": "acme",
                "owner": {"name": "ACME"},
                "plugins": [{"name": "theirs", "source": "./plugins/theirs"}],
            }
        ),
        "plugins/theirs/.claude-plugin/plugin.json": json.dumps({"name": "theirs"}),
    }
    for rel, text in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_bytes(text.encode())
    git(tmp_path, "init", "-q", "-b", "main", str(work))
    commit(work, "init")
    bare = tmp_path / "recipient.git"
    git(tmp_path, "clone", "-q", "--bare", str(work), str(bare))
    return bare


@pytest.fixture
def distro(source: Path, target: Path) -> Path:
    """The `acme` distro as a marketplace with a merged plugin, delivered by push to `target`; source committed."""
    (source / "distros").mkdir(exist_ok=True)
    (source / "distros/skillship.yaml").write_text(SETTINGS, encoding="utf-8")
    for rel, text in {
        "ci/checks/gate.py": GATE,
        "ci/checks/readme.md": "# Checks\n",
        "ci/github.yml": "name: checks\n",
        "ci/gitlab.yml": "checks:\n  script: [true]\n",
        "ci/hook": "#!/bin/sh\nexit 0\n",
    }.items():
        (source / rel).parent.mkdir(parents=True, exist_ok=True)
        (source / rel).write_bytes(text.encode())
    write_profile(source, "acme", profile(target))
    git(source, "add", "-A")  # skillship delivers git-tracked files only
    assert run(source, "lock", "acme") == 0
    commit(source, "distro")
    return source


LAYOUT = (
    "    layout:\n      shape: marketplace\n      flatten: true\n"
    "      plugin-name: acme-billing\n      plugin-description: ACME billing.\n"
)


def profile(target: Path, extra: str = "", forge: str = "github") -> str:
    return (
        "recipient: ACME\n"
        "include: [billing:invoice-draft]\n"
        "acknowledge: [ledger:ledger-audit]\n"
        "license: none\n"
        f"targets:\n  - type: git\n    url: {target.as_uri()}\n    branch: main\n"
        f"    forge: {forge}\n" + LAYOUT + extra
    )


def run(source: Path, *argv: str) -> int:
    return main(["-C", str(source), *argv])


def checkout(target: Path, where: Path) -> Path:
    if where.exists():
        git(where, "pull", "-q", "--ff-only")
    else:
        git(target.parent, "clone", "-q", str(target), str(where))
    return where


def record(work: Path, name: str = "acme") -> dict:
    doc = json.loads((work / ".skillship.json").read_text(encoding="utf-8"))
    return doc["distros"][name]


def put_record(target: Path, tmp: Path, doc: dict) -> None:
    recipient_commit(target, tmp, {".skillship.json": json.dumps(doc, indent=2) + "\n"})


LEDGER = """\
recipient: ACME
include: [ledger:tax-report]
license: none
targets:
  - type: git
    url: {url}
    branch: main
    forge: github
    layout:
      shape: marketplace
      flatten: true
      plugin-name: {plugin}
      plugin-description: ACME ledger.
{extra}"""


def second_distro(source: Path, target: Path, plugin: str, extra: str) -> None:
    """A second distro of the same source repo for the same target, locked and committed."""
    text = LEDGER.format(url=target.as_uri(), plugin=plugin, extra=extra)
    write_profile(source, "acme-ledger", text)
    git(source, "add", "-A")
    assert run(source, "lock", "acme-ledger") == 0
    commit(source, "second distro")


def recipient_commit(target: Path, tmp: Path, edit: dict[str, str]) -> None:
    work = checkout(target, tmp / "edit")
    for rel, text in edit.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_bytes(text.encode())
    commit(work, "recipient change")
    git(work, "push", "-q", "origin", "HEAD:main")


# -- the lock -----------------------------------------------------------------


def test_the_lock_lists_the_target_files_with_their_ownership(distro: Path):
    lock = (distro / "distros/acme/distro.lock.yaml").read_text(encoding="utf-8")
    assert "target-files:\n  checks:\n    gate: " in lock
    assert (
        "    - path: checks/README.md\n"
        "      from: ci/checks/readme.md\n"
        "      ownership: owned\n"
    ) in lock
    assert "path: .github/workflows/checks.yml" in lock
    assert "forge: github" in lock
    assert ".gitlab/ci/checks.yml" not in lock  # no target on GitLab
    assert (
        "    - path: .githooks/pre-commit\n"
        "      from: ci/hook\n"
        "      ownership: seeded\n"
        "      mode: '755'\n"
    ) in lock


def test_a_profile_opts_out_of_a_set(distro: Path, target: Path):
    write_profile(distro, "acme", profile(target, "target-files: {checks: false}\n"))
    assert run(distro, "lock", "acme") == 0
    assert "target-files" not in (distro / "distros/acme/distro.lock.yaml").read_text()


def test_opting_out_of_an_unknown_set_is_refused(distro: Path, target: Path, capsys):
    write_profile(distro, "acme", profile(target, "target-files: {nope: false}\n"))
    assert run(distro, "lock", "acme") == 1
    assert "names no set of distros/skillship.yaml" in capsys.readouterr().err


def test_no_target_files_without_a_marketplace(distro: Path, target: Path):
    text = profile(target).replace(LAYOUT, "    layout: {shape: skills}\n")
    write_profile(distro, "acme", text)
    assert run(distro, "lock", "acme") == 0
    assert "target-files" not in (distro / "distros/acme/distro.lock.yaml").read_text()


@pytest.mark.parametrize(
    ("target", "forge"),
    [
        ({"url": "https://github.com/acme/skills.git"}, "github"),
        ({"url": "git@github.com:acme/skills.git"}, "github"),
        ({"url": "https://gitlab.com/acme/skills.git"}, "gitlab"),
        ({"url": "https://gitlab.example.com/acme/skills.git"}, "gitlab"),
        ({"url": "https://git.example.com/skills.git"}, None),
        ({"url": "https://git.example.com/skills.git", "forge": "gitlab"}, "gitlab"),
    ],
)
def test_the_forge_comes_from_the_url_or_the_target(target, forge):
    assert forge_of(target) == forge


# -- deliver ------------------------------------------------------------------


def test_deliver_pushes_one_signed_commit_by_ownership(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    assert "pushed to `main`" in capsys.readouterr().out
    work = checkout(target, tmp_path / "check")
    assert "gpgsig" in git(work, "cat-file", "-p", "HEAD")
    assert git(work, "log", "--format=%s", "-1").startswith(
        "chore: deliver acme from source@"
    )

    text = (work / KNOWLEDGE).read_text(encoding="utf-8")
    assert "`/acme-billing:ledger-knowledge`" in text  # flattened
    assert (work / "checks/README.md").read_text() == "# Checks\n"
    assert (work / ".github/workflows/checks.yml").is_file()
    assert not (work / ".gitlab").exists()
    assert git(work, "ls-files", "-s", ".githooks/pre-commit").startswith("100755")

    market = json.loads((work / ".claude-plugin/marketplace.json").read_text())
    assert market["name"] == "acme" and market["owner"] == {"name": "ACME"}
    assert [p["name"] for p in market["plugins"]] == ["theirs", "acme-billing"]

    doc = json.loads((work / ".skillship.json").read_text(encoding="utf-8"))
    assert list(doc) == ["distros"] and list(doc["distros"]) == ["acme"]
    rec = record(work)
    assert rec["source"] == "source@" + git(distro, "rev-parse", "HEAD").strip()
    assert rec["plugins"] == ["acme-billing"]
    ownership = {p: m["ownership"] for p, m in rec["files"].items()}
    assert ownership[KNOWLEDGE] == "owned"
    assert ownership["checks/gate.py"] == "owned"
    assert ownership[".github/workflows/checks.yml"] == "seeded"
    assert ownership[".claude-plugin/marketplace.json"] == "merged"
    assert "README.md" not in ownership  # the recipient's own

    assert run(distro, "deliver", "acme") == 0
    assert "up to date, nothing to deliver" in capsys.readouterr().out


def test_dry_run_pushes_nothing(distro: Path, target: Path, capsys):
    before = git(target, "rev-parse", "main")
    assert run(distro, "deliver", "acme", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "would deliver to `main` (push)" in out
    assert KNOWLEDGE in out
    assert git(target, "rev-parse", "main") == before


DRAFT = "plugins/billing/skills/invoice-draft/SKILL.md"


def edit(source: Path, rel: str, message: str) -> None:
    """Append a line to a source file and commit it as `message`."""
    path = source / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    before = path.read_text(encoding="utf-8") if path.exists() else ""
    path.write_text(before + f"\n{message}\n", encoding="utf-8")
    commit(source, message)


def test_the_commit_names_the_source_change_behind_it(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    edit(distro, DRAFT, "fix(invoice-draft): round the totals (#7)")
    edit(distro, "notes/internal.md", "docs: note for another recipient")
    assert run(distro, "deliver", "acme") == 0
    # `#7` would be the target repo's issue 7
    assert (
        "  - fix(invoice-draft): round the totals (source#7)" in capsys.readouterr().out
    )
    work = checkout(target, tmp_path / "check")
    message = git(work, "log", "--format=%B", "-1")
    head = git(distro, "rev-parse", "HEAD").strip()
    assert message.splitlines()[:4] == [
        "fix(invoice-draft): round the totals (source#7)",
        "",
        "- fix(invoice-draft): round the totals (source#7)",
        "",
    ]
    assert f"Delivery of acme by skillship from source@{head}: 1 changed." in message
    assert "another recipient" not in message


def test_several_source_changes_are_listed_under_the_weightiest(
    distro: Path, target: Path, tmp_path: Path
):
    assert run(distro, "deliver", "acme") == 0
    edit(distro, DRAFT, "feat(invoice-draft): add the reverse-charge case")
    git(
        distro, "rm", "-q", "plugins/billing/skills/invoice-knowledge/references/vat.md"
    )
    assert run(distro, "lock", "acme") == 0
    commit(distro, "docs(invoice-knowledge): drop the VAT table")
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    assert git(work, "log", "--format=%B", "-1").splitlines()[:4] == [
        "feat(invoice-draft): add the reverse-charge case (+1 more)",
        "",
        "- feat(invoice-draft): add the reverse-charge case",
        "- docs(invoice-knowledge): drop the VAT table",
    ]


def test_a_commit_about_a_skill_left_out_is_rescoped_to_what_it_ships(
    distro: Path, target: Path, tmp_path: Path
):
    assert run(distro, "deliver", "acme") == 0
    (distro / "plugins/ledger/skills/tax-report/SKILL.md").write_text(
        "edited\n", encoding="utf-8"
    )
    edit(distro, DRAFT, "feat(tax-report): file the quarterly report")
    edit(distro, DRAFT, "docs(invoice-draft): explain the totals")
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    # the feat would win, but it is about a skill ACME does not receive
    assert git(work, "log", "--format=%B", "-1").splitlines()[:4] == [
        "docs(invoice-draft): explain the totals (+1 more)",
        "",
        "- feat(invoice-draft): file the quarterly report",
        "- docs(invoice-draft): explain the totals",
    ]


def test_a_target_keeps_the_plain_commit_message(
    distro: Path, target: Path, tmp_path: Path
):
    write_profile(distro, "acme", profile(target, "    commit-message: plain\n"))
    assert run(distro, "lock", "acme") == 0
    commit(distro, "plain messages")
    assert run(distro, "deliver", "acme") == 0
    edit(distro, DRAFT, "fix(invoice-draft): round the totals")
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    message = git(work, "log", "--format=%B", "-1")
    assert message.startswith("chore: deliver acme from source@")
    assert "round the totals" not in message


def test_a_delivery_no_source_commit_explains_keeps_the_plain_message(
    distro: Path, target: Path, tmp_path: Path
):
    assert run(distro, "deliver", "acme") == 0
    recipient_commit(target, tmp_path, {KNOWLEDGE: "edited by the recipient\n"})
    edit(distro, "notes/internal.md", "docs: note for another recipient")
    assert run(distro, "deliver", "acme", "--overwrite", KNOWLEDGE) == 0
    work = checkout(target, tmp_path / "check")
    assert git(work, "log", "--format=%s", "-1").startswith(
        "chore: deliver acme from source@"
    )


def test_the_headline_is_the_weightiest_change_and_fits():
    assert headline(["docs: a"]) == "docs: a"
    assert (
        headline(["fix: a", "feat: b", "feat(x): c", "tidy up"])
        == "feat(x): c (+3 more)"
    )
    assert (
        headline(["feat: a", "refactor(x)!: b", "fix: c"])
        == "refactor(x)!: b (+2 more)"
    )
    long = headline(["feat: " + "x" * 200, "docs: a"])
    assert len(long) == 100 and long.endswith("… (+1 more)")


def test_each_target_gets_its_own_layout(distro: Path, target: Path, capsys):
    import zipfile

    write_profile(distro, "acme", profile(target, "  - {type: archive}\n"))
    assert run(distro, "lock", "acme") == 0
    commit(distro, "a second target")
    assert run(distro, "deliver", "acme", "--dry-run", "--target", "git") == 0
    assert KNOWLEDGE in capsys.readouterr().out  # the flattened marketplace
    assert run(distro, "deliver", "acme", "--target", "archive") == 0
    with zipfile.ZipFile(distro / "dist/acme/acme-skills.zip") as zf:
        names = zf.namelist()
    assert "skills/invoice-knowledge/SKILL.md" in names
    # target files belong to the marketplace in the git target, not to the zip
    assert not any(n.startswith(("checks/", ".github/", "plugins/")) for n in names)


def test_a_failing_gate_stops_the_delivery(distro: Path, target: Path, capsys):
    skill = distro / "plugins/billing/skills/invoice-draft/SKILL.md"
    skill.write_text(skill.read_text() + "\nFAIL-GATE\n", encoding="utf-8")
    commit(distro)
    before = git(target, "rev-parse", "main")
    assert run(distro, "deliver", "acme") == 1
    assert "the `checks` gate failed" in capsys.readouterr().err
    assert git(target, "rev-parse", "main") == before


def test_deliver_refuses_uncommitted_source_changes(distro: Path, capsys):
    skill = distro / "plugins/billing/skills/invoice-draft/SKILL.md"
    skill.write_text(skill.read_text() + "\nmore\n", encoding="utf-8")
    assert run(distro, "deliver", "acme") == 1
    assert "uncommitted changes" in capsys.readouterr().err


def test_a_file_that_stops_shipping_is_removed(
    distro: Path, target: Path, tmp_path: Path
):
    assert run(distro, "deliver", "acme") == 0
    git(
        distro, "rm", "-q", "plugins/billing/skills/invoice-knowledge/references/vat.md"
    )
    assert run(distro, "lock", "acme") == 0
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    assert not (work / f"{MERGED}/skills/invoice-knowledge/references").exists()
    assert (
        f"{MERGED}/skills/invoice-knowledge/references/vat.md"
        not in record(work)["files"]
    )


def test_a_seeded_file_stays_the_recipients(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    recipient_commit(target, tmp_path, {".github/workflows/checks.yml": "name: ours\n"})
    (distro / "ci/github.yml").write_text("name: newer\n", encoding="utf-8")
    skill = distro / "plugins/billing/skills/invoice-draft/SKILL.md"
    skill.write_text(skill.read_text() + "\nmore\n", encoding="utf-8")
    commit(distro)
    capsys.readouterr()
    assert run(distro, "deliver", "acme") == 0
    assert (
        "seeded `.github/workflows/checks.yml` has a newer template"
        in capsys.readouterr().out
    )
    work = checkout(target, tmp_path / "check")
    assert (work / ".github/workflows/checks.yml").read_text() == "name: ours\n"


def test_a_newer_seeded_template_is_announced_once_with_its_patch(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    workflow = ".github/workflows/checks.yml"
    assert run(distro, "deliver", "acme") == 0
    recipient_commit(target, tmp_path, {workflow: "# ours\nname: checks\n"})
    (distro / "ci/github.yml").write_text(
        "name: checks\non: [push]  \n", encoding="utf-8"
    )
    commit(distro)

    # nothing else changed: the delivery is a commit for the announcement alone
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    message = git(work, "log", "-1", "--format=%B")
    assert "Seeded files with a newer template" in message
    assert f"{workflow}, from ci/github.yml:" in message
    patch = message[message.index("diff --git") :]
    assert "+on: [push]  \n" in patch  # trailing blanks kept
    (tmp_path / "seeded.patch").write_text(patch, encoding="utf-8", newline="\n")
    # a hunk at line 1 of a file the recipient prepended to: only a 3-way apply fits it
    git(work, "apply", "-3", str(tmp_path / "seeded.patch"))
    assert (work / workflow).read_text() == "# ours\nname: checks\non: [push]  \n"
    git(work, "reset", "-q", "--hard")  # -3 also staged it
    entry = record(work)["files"][workflow]
    assert entry["ownership"] == "seeded" and entry["source-sha256"] != entry["sha256"]

    capsys.readouterr()
    assert run(distro, "deliver", "acme") == 0
    assert "up to date" in capsys.readouterr().out

    # a second change, the first patch never applied: the patch still starts from
    # the seeded version, which the recipient's history holds, and repeats the first
    (distro / "ci/github.yml").write_text(
        "name: checks\non: [push]  \njobs: {}\n", encoding="utf-8"
    )
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    message = git(work, "log", "-1", "--format=%B")
    patch = message[message.index("diff --git") :]
    assert "+on: [push]  \n+jobs: {}\n" in patch
    (tmp_path / "seeded.patch").write_text(patch, encoding="utf-8", newline="\n")
    git(work, "apply", "-3", str(tmp_path / "seeded.patch"))
    assert (work / workflow).read_text() == (
        "# ours\nname: checks\non: [push]  \njobs: {}\n"
    )


HOOKS = """\
      - from: [ci/hooks-base.yaml, ci/hooks-checks.yaml]
        to: .pre-commit-config.yaml
        announce: ci/hooks-checks.yaml
        ownership: seeded
"""


def with_hooks(distro: Path) -> None:
    """Add a seeded `.pre-commit-config.yaml` joined from two files to the settings."""
    settings = distro / "distros/skillship.yaml"
    settings.write_text(settings.read_text() + HOOKS, encoding="utf-8")
    (distro / "ci/hooks-base.yaml").write_text("repos:\n  - repo: base\n")
    (distro / "ci/hooks-checks.yaml").write_text("\n  - repo: checks\n")
    git(distro, "add", "-A")
    assert run(distro, "lock", "acme") == 0
    commit(distro, "hooks")


def test_a_seeded_file_joins_its_sources_in_order(
    distro: Path, target: Path, tmp_path: Path
):
    with_hooks(distro)
    lock = (distro / "distros/acme/distro.lock.yaml").read_text()
    assert "from:\n      - ci/hooks-base.yaml\n      - ci/hooks-checks.yaml\n" in lock
    assert "announce: ci/hooks-checks.yaml" in lock
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    hooks = ".pre-commit-config.yaml"
    assert (work / hooks).read_text() == (
        "repos:\n  - repo: base\n\n  - repo: checks\n"
    )
    assert record(work)["files"][hooks]["ownership"] == "seeded"
    assert "Files you already had" not in git(work, "log", "-1", "--format=%B")

    # a newer part is announced as a patch of the joined file, like any seeded file
    (distro / "ci/hooks-base.yaml").write_text("repos:\n  - repo: base2\n")
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    message = git(work, "log", "-1", "--format=%B")
    assert f"{hooks}, from ci/hooks-base.yaml + ci/hooks-checks.yaml:" in message
    assert "-  - repo: base\n+  - repo: base2\n" in message


def test_a_file_the_recipient_has_gets_the_announcement_once(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    hooks = ".pre-commit-config.yaml"
    recipient_commit(target, tmp_path, {hooks: "repos: []  # ours\n"})
    with_hooks(distro)
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    assert (work / hooks).read_text() == "repos: []  # ours\n"
    message = git(work, "log", "-1", "--format=%B")
    assert "Files you already had" in message
    assert f"{hooks}, from ci/hooks-checks.yaml:\n\n  - repo: checks\n" in message
    assert record(work)["files"][hooks]["ownership"] == "announced"

    capsys.readouterr()
    assert run(distro, "deliver", "acme") == 0
    assert "up to date" in capsys.readouterr().out

    (distro / "ci/hooks-checks.yaml").write_text("\n  - repo: checks2\n")
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    assert "  - repo: checks2" in git(work, "log", "-1", "--format=%B")
    assert (work / hooks).read_text() == "repos: []  # ours\n"


def test_only_a_seeded_file_joins_or_announces(distro: Path, capsys):
    settings = distro / "distros/skillship.yaml"
    settings.write_text(
        settings.read_text() + HOOKS.replace("seeded", "owned"), encoding="utf-8"
    )
    (distro / "ci/hooks-base.yaml").write_text("a\n")
    (distro / "ci/hooks-checks.yaml").write_text("b\n")
    git(distro, "add", "-A")
    assert run(distro, "lock", "acme") == 1
    assert "which only a `seeded` file can" in capsys.readouterr().err


def test_announced_notes_fence_text_holding_backticks():
    from skillship.deliver import Announcement, announced_notes

    item = Announcement(".x", "ci/x", b"a ``` b\n")
    notes = announced_notes([item], markdown=True)
    assert "\n````\na ``` b\n````\n" in notes


def test_seeded_notes_fence_a_patch_holding_backticks():
    from skillship.deliver import SeededUpdate, seeded_notes

    update = SeededUpdate("a.md", "t/a.md", b"diff --git a/a.md b/a.md\n+````x\n")
    notes = seeded_notes([update], "src@abc", markdown=True)
    assert "`````diff\n" in notes and notes.rstrip().endswith("`````")


def test_a_versioned_plugin_gets_a_patch_bump_when_it_changes(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    manifest = f"{MERGED}/.claude-plugin/plugin.json"
    work = checkout(target, tmp_path / "edit")
    data = json.loads((work / manifest).read_text())
    data["version"] = "1.0.0"
    recipient_commit(target, tmp_path, {manifest: json_text(data)})

    capsys.readouterr()
    assert (
        run(distro, "deliver", "acme") == 0
    )  # a version is no drift, and nothing changed
    assert "up to date" in capsys.readouterr().out

    skill = distro / "plugins/billing/skills/invoice-draft/SKILL.md"
    skill.write_text(skill.read_text() + "\nmore\n", encoding="utf-8")
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    assert "acme-billing: version 1.0.0 -> 1.0.1" in capsys.readouterr().out
    work = checkout(target, tmp_path / "check")
    assert json.loads((work / manifest).read_text())["version"] == "1.0.1"


def test_version_keep_leaves_the_version(distro: Path, target: Path, tmp_path: Path):
    write_profile(distro, "acme", profile(target, "version: keep\n"))
    assert run(distro, "lock", "acme") == 0
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    manifest = f"{MERGED}/.claude-plugin/plugin.json"
    work = checkout(target, tmp_path / "edit")
    data = json.loads((work / manifest).read_text())
    data["version"] = "2.3.4"
    recipient_commit(target, tmp_path, {manifest: json.dumps(data) + "\n"})
    skill = distro / "plugins/billing/skills/invoice-draft/SKILL.md"
    skill.write_text(skill.read_text() + "\nmore\n", encoding="utf-8")
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    assert json.loads((work / manifest).read_text())["version"] == "2.3.4"


def test_gitlab_gets_a_ci_file_including_the_job(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    write_profile(distro, "acme", profile(target, forge="gitlab"))
    assert run(distro, "lock", "acme") == 0
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    assert (
        work / ".gitlab-ci.yml"
    ).read_text() == "include:\n  - local: .gitlab/ci/checks.yml\n"
    assert record(work)["files"][".gitlab-ci.yml"]["ownership"] == "seeded"
    assert not (work / ".github").exists()


def test_a_recipients_gitlab_ci_file_is_never_edited(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    recipient_commit(target, tmp_path, {".gitlab-ci.yml": "stages: [test]\n"})
    write_profile(distro, "acme", profile(target, forge="gitlab"))
    assert run(distro, "lock", "acme") == 0
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    assert "- local: .gitlab/ci/checks.yml" in capsys.readouterr().out
    work = checkout(target, tmp_path / "check")
    assert (work / ".gitlab-ci.yml").read_text() == "stages: [test]\n"


def test_two_distros_share_a_target(distro: Path, target: Path, tmp_path: Path):
    second_distro(distro, target, "acme-ledger", "target-files: {checks: false}\n")
    assert run(distro, "deliver", "acme") == 0
    assert run(distro, "deliver", "acme-ledger") == 0
    work = checkout(target, tmp_path / "check")
    ledger = "plugins/acme-ledger/skills/tax-report/SKILL.md"
    assert KNOWLEDGE in record(work)["files"]
    assert ledger not in record(work)["files"]
    theirs = record(work, "acme-ledger")
    assert ledger in theirs["files"]
    assert theirs["plugins"] == ["acme-ledger"]
    assert not [p for p in theirs["files"] if p.startswith("checks/")]
    market = json.loads((work / ".claude-plugin/marketplace.json").read_text())
    assert [p["name"] for p in market["plugins"]] == [
        "theirs",
        "acme-billing",
        "acme-ledger",
    ]

    # the first distro delivers again: the second one's files and record stay
    skill = distro / "plugins/billing/skills/invoice-draft/SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + "\nMore.\n", encoding="utf-8")
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    assert (work / ledger).is_file()
    assert record(work, "acme-ledger") == theirs
    market = json.loads((work / ".claude-plugin/marketplace.json").read_text())
    assert "acme-ledger" in [p["name"] for p in market["plugins"]]


def test_a_file_of_another_distros_delivery_is_refused(
    distro: Path, target: Path, capsys
):
    second_distro(distro, target, "acme-ledger", "")  # ships the `checks` set as well
    assert run(distro, "deliver", "acme") == 0
    assert run(distro, "deliver", "acme-ledger") == 1
    err = capsys.readouterr().err
    assert "belongs to the delivery of distro `acme`" in err
    assert "target-files: {<set>: false}" in err


def test_a_plugin_of_another_distro_is_refused(distro: Path, target: Path, capsys):
    second_distro(distro, target, "acme-billing", "target-files: {checks: false}\n")
    assert run(distro, "deliver", "acme") == 0
    assert run(distro, "deliver", "acme-ledger") == 1
    assert "plugin `acme-billing` as delivered by distro `acme`" in (
        capsys.readouterr().err
    )


def test_a_record_of_the_old_form_is_read_and_rewritten(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "edit")
    put_record(target, tmp_path, {"distro": "acme", **record(work)})
    assert run(distro, "deliver", "acme") == 0
    assert "up to date" in capsys.readouterr().out
    skill = distro / "plugins/billing/skills/invoice-draft/SKILL.md"
    skill.write_text(skill.read_text(encoding="utf-8") + "\nMore.\n", encoding="utf-8")
    commit(distro)
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    assert "distro" not in record(work)
    assert (work / KNOWLEDGE).is_file()


def test_an_old_record_of_another_distro_is_kept(
    distro: Path, target: Path, tmp_path: Path
):
    other = {"files": {}, "source": "elsewhere@" + "0" * 40}
    put_record(target, tmp_path, {"distro": "other", **other})
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    assert record(work, "other") == other
    assert KNOWLEDGE in record(work)["files"]


def test_a_distro_of_the_same_name_from_another_source_is_refused(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "edit")
    forged = record(work)
    forged["source"] = "elsewhere@" + "0" * 40
    put_record(target, tmp_path, {"distros": {"acme": forged}})
    assert run(distro, "deliver", "acme") == 1
    assert "delivered from `elsewhere`" in capsys.readouterr().err


def test_merge_request_mode_needs_gitlab(distro: Path, target: Path, capsys):
    write_profile(
        distro,
        "acme",
        profile(target).replace(
            "    forge: github\n", "    forge: github\n    mode: merge-request\n"
        ),
    )
    assert run(distro, "lock", "acme") == 0
    commit(distro)
    assert run(distro, "deliver", "acme") == 1
    assert "needs a GitLab target" in capsys.readouterr().err


# -- drift --------------------------------------------------------------------


def test_drift_stops_a_delivery_and_merges_back_through_the_flattening(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "edit")
    text = (work / KNOWLEDGE).read_text(encoding="utf-8")
    edited = text.replace("Post entries with", "Always post entries with")
    assert edited != text
    recipient_commit(target, tmp_path, {KNOWLEDGE: edited})

    capsys.readouterr()
    assert run(distro, "deliver", "acme") == 1
    err = capsys.readouterr().err
    assert f"{KNOWLEDGE} (modified)" in err
    assert "skillship drift acme" in err

    assert run(distro, "drift", "acme") == 1
    out = capsys.readouterr().out
    assert "clean" in out and KNOWLEDGE in out, out
    src = "plugins/billing/skills/invoice-knowledge/SKILL.md"
    patch = distro / "dist/acme/drift" / f"{src}.patch"
    assert patch.is_file()
    git(distro, "apply", str(patch))
    merged = (distro / src).read_text(encoding="utf-8")
    assert (
        "Always post entries with `/ledger:ledger-knowledge`." in merged
    )  # not flattened
    assert git(distro, "diff", "--stat").count("|") == 1

    git(distro, "checkout", "-q", "--", src)
    assert run(distro, "deliver", "acme", "--overwrite", KNOWLEDGE) == 0
    capsys.readouterr()
    assert run(distro, "drift", "acme") == 0
    assert "no drift" in capsys.readouterr().out


def test_a_change_taken_back_no_longer_stops_a_delivery(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "edit")
    text = (work / KNOWLEDGE).read_text(encoding="utf-8")
    recipient_commit(
        target,
        tmp_path,
        {KNOWLEDGE: text.replace("Post entries with", "Always post entries with")},
    )
    assert run(distro, "drift", "acme") == 1
    src = "plugins/billing/skills/invoice-knowledge/SKILL.md"
    git(distro, "apply", str(distro / "dist/acme/drift" / f"{src}.patch"))
    commit(distro)
    capsys.readouterr()
    assert run(distro, "deliver", "acme") == 0, capsys.readouterr().err
    assert run(distro, "drift", "acme") == 0
    assert "no drift" in capsys.readouterr().out


def test_drift_merges_onto_a_source_that_moved_on(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "edit")
    text = (work / KNOWLEDGE).read_text(encoding="utf-8")
    recipient_commit(
        target,
        tmp_path,
        {KNOWLEDGE: text.replace("Post entries with", "Always post entries with")},
    )
    src = distro / "plugins/billing/skills/invoice-knowledge/SKILL.md"
    src.write_text(
        src.read_text(encoding="utf-8") + "\nA new closing line.\n", encoding="utf-8"
    )
    commit(distro)
    assert run(distro, "drift", "acme") == 1
    patch = (
        distro
        / "dist/acme/drift/plugins/billing/skills/invoice-knowledge/SKILL.md.patch"
    )
    git(distro, "apply", "--check", str(patch))


def test_drift_reports_a_deleted_and_a_generated_file(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "edit")
    git(work, "rm", "-q", "checks/README.md")
    (work / f"{MERGED}/README.md").write_text("# Ours\n", encoding="utf-8")
    commit(work)
    git(work, "push", "-q", "origin", "HEAD:main")
    capsys.readouterr()
    assert run(distro, "drift", "acme") == 1
    out = capsys.readouterr().out
    assert "deleted" in out and "checks/README.md" in out
    assert "generated" in out and f"{MERGED}/README.md" in out


def test_a_symlink_in_the_target_is_never_followed(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    outside = tmp_path / "outside"
    outside.mkdir()
    git(tmp_path, "config", "--global", "core.symlinks", "true")
    work = checkout(target, tmp_path / "edit")
    try:
        (work / "checks").symlink_to(outside, target_is_directory=True)
    except OSError:
        pytest.skip("this account cannot create symlinks")
    commit(work, "a symlink out of the repo")
    git(work, "push", "-q", "origin", "HEAD:main")
    assert run(distro, "deliver", "acme") == 1
    assert "passes through a symlink" in capsys.readouterr().err
    assert not any(outside.iterdir())


def test_a_forged_record_entry_never_deletes_a_recipient_file(
    distro: Path, target: Path, tmp_path: Path, capsys
):
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "edit")
    forged = record(work)
    readme = (work / "README.md").read_bytes()
    forged["files"]["README.md"] = {
        "ownership": "owned",
        "sha256": content_hash("README.md", readme),
    }
    put_record(target, tmp_path, {"distros": {"acme": forged}})
    assert run(distro, "deliver", "acme") == 0
    assert "`README.md` no longer ships, but the source does not confirm" in (
        capsys.readouterr().out
    )
    work = checkout(target, tmp_path / "check")
    assert (work / "README.md").read_bytes() == readme
    assert "README.md" not in record(work)["files"]


@pytest.mark.parametrize("path", [".GIT/config", ".git./config", "a/.git /x", ".git"])
def test_a_path_into_git_is_refused_in_any_spelling(tmp_path: Path, path: str):
    (tmp_path / ".git").mkdir()
    (tmp_path / ".git/config").write_text("")
    with pytest.raises(SkillshipError, match="leaves the target repo"):
        inside(tmp_path, path)


@pytest.mark.parametrize(
    "forged", ["HEAD", "HEAD~1", "--orphan", "other@{sha}", "source@{short}"]
)
def test_a_record_naming_no_exact_ancestor_rebuilds_nothing(
    distro: Path, target: Path, tmp_path: Path, forged: str
):
    from skillship import profile as profile_mod
    from skillship.deliver import base_delivery
    from skillship.source import SourceRepo

    sha = git(distro, "rev-parse", "HEAD").strip()
    repo = SourceRepo(distro)
    source = forged.format(sha=sha, short=sha[:12]).replace("source", repo.name())
    record_ = {"source": source if "@" in source else f"{repo.name()}@{source}"}
    prof = profile_mod.load(distro, "acme")
    (git_target,) = prof.targets
    assert base_delivery(repo, prof, record_, git_target, tmp_path / "base") is None
    assert base_delivery(
        repo, prof, {"source": f"{repo.name()}@{sha}"}, git_target, tmp_path / "ok"
    )


# -- CI credentials -----------------------------------------------------------


def ci_env(monkeypatch: pytest.MonkeyPatch, key: str, passphrase: str) -> None:
    monkeypatch.setenv("DISTRO_SIGNING_KEY", key)
    monkeypatch.setenv("DISTRO_SIGNING_KEY_PASSPHRASE", passphrase)
    monkeypatch.setenv("DISTRO_COMMITTER_NAME", "Distro Bot")
    monkeypatch.setenv("DISTRO_COMMITTER_EMAIL", "bot@example.invalid")


def test_ci_signs_with_a_passphrase_protected_ssh_key(
    distro: Path, target: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    key = tmp_path / "ci-key"
    subprocess.run(
        [
            "ssh-keygen",
            "-q",
            "-t",
            "ed25519",
            "-N",
            "s3cret",
            "-C",
            "ci",
            "-f",
            str(key),
        ],
        check=True,
    )
    ci_env(monkeypatch, key.read_text(), "s3cret")
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    raw = git(work, "cat-file", "commit", "HEAD")
    assert "-----BEGIN SSH SIGNATURE-----" in raw
    assert "author Distro Bot <bot@example.invalid>" in raw
    signers = tmp_path / "allowed"
    signers.write_text(f"bot@example.invalid {key.with_suffix('.pub').read_text()}")
    git(
        work,
        "-c",
        f"gpg.ssh.allowedSignersFile={signers.as_posix()}",
        "verify-commit",
        "HEAD",
    )


def test_ci_signs_with_a_passphrase_protected_gpg_key(
    distro: Path, target: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    # short: the gpg-agent socket lives in it, and its path has a length limit
    home = Path(tempfile.mkdtemp(prefix="gpg-"))
    from skillship.ci import gpg_home

    env = {**os.environ, "GNUPGHOME": gpg_home(home)}
    gpg = ["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase", "s3cret"]
    try:
        subprocess.run(
            [*gpg, "--quick-gen-key", "Distro Bot <bot@example.invalid>", "ed25519", "sign", "never"],
            env=env, check=True, capture_output=True,
        )  # fmt: skip
    except (OSError, subprocess.CalledProcessError):
        pytest.skip("gpg cannot generate a key here")
    secret = subprocess.run(
        [*gpg, "--armor", "--export-secret-keys"],
        env=env,
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    subprocess.run(["gpgconf", "--kill", "gpg-agent"], env=env, check=False)
    ci_env(monkeypatch, secret, "s3cret")
    assert run(distro, "deliver", "acme") == 0
    work = checkout(target, tmp_path / "check")
    raw = git(work, "cat-file", "commit", "HEAD")
    assert "-----BEGIN PGP SIGNATURE-----" in raw
    assert "committer Distro Bot <bot@example.invalid>" in raw
    done = subprocess.run(
        ["git", "-C", str(work), "verify-commit", "HEAD"],
        env=env,
        capture_output=True,
        check=False,
    )
    subprocess.run(["gpgconf", "--kill", "gpg-agent"], env=env, check=False)
    assert done.returncode == 0, done.stderr


def test_ci_needs_a_committer_for_its_key(
    distro: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    # split, so the plugin checks' secret scan does not take the fake header for a key
    fake_key = "-----BEGIN OPENSSH " + "PRIVATE KEY-----\nx\n"
    monkeypatch.setenv("DISTRO_SIGNING_KEY", fake_key)
    assert run(distro, "deliver", "acme") == 1
    assert (
        "DISTRO_COMMITTER_NAME or DISTRO_COMMITTER_EMAIL is not"
        in capsys.readouterr().err
    )


def test_ci_refuses_an_unknown_key(
    distro: Path, monkeypatch: pytest.MonkeyPatch, capsys
):
    ci_env(monkeypatch, "not a key", "")
    assert run(distro, "deliver", "acme") == 1
    assert "neither an OpenSSH private key" in capsys.readouterr().err


def test_ci_token_goes_to_git_as_a_header_for_the_target_host(
    monkeypatch: pytest.MonkeyPatch,
):
    import base64

    from skillship import ci, gitops

    monkeypatch.setenv("DISTRO_DEPLOY_TOKEN", "t0ken")
    with ci.credentials(
        "https://gitlab.example.com/acme/plugins.git", "gitlab"
    ) as args:
        env = dict(gitops.EXTRA_ENV)
    assert args == [] and not gitops.EXTRA_ENV
    assert env["GIT_CONFIG_KEY_0"] == "http.https://gitlab.example.com/.extraHeader"
    assert (
        env["GIT_CONFIG_VALUE_0"]
        == "Authorization: Basic " + base64.b64encode(b"oauth2:t0ken").decode()
    )
    assert env["GITLAB_TOKEN"] == "t0ken" and env["GITLAB_HOST"] == "gitlab.example.com"
    with ci.credentials("https://github.com/acme/plugins.git", "github"):
        assert gitops.EXTRA_ENV["GH_TOKEN"] == "t0ken"
        assert (
            "x-access-token"
            in base64.b64decode(
                gitops.EXTRA_ENV["GIT_CONFIG_VALUE_0"].split()[-1]
            ).decode()
        )
    with (
        pytest.raises(SkillshipError, match="authenticates over HTTPS"),
        ci.credentials("git@github.com:acme/plugins.git", "github"),
    ):
        pass


def test_ci_opens_a_merge_request_through_the_api(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from skillship import gitops

    git(tmp_path, "init", "-q", str(tmp_path / "c"))
    clone = tmp_path / "c"
    git(
        clone,
        "remote",
        "add",
        "origin",
        "https://gitlab.example.com/acme/sub/plugins.git",
    )
    calls = []

    def fake(url, method, data=None):
        calls.append((method, url, data))
        if method == "GET":  # a fork's merge request from a branch of the same name
            return [{"iid": 9, "project_id": 1, "source_project_id": 2}]
        return {"web_url": "https://mr/1"}

    monkeypatch.setattr(gitops, "_gitlab", fake)
    monkeypatch.setitem(gitops.EXTRA_ENV, "GITLAB_TOKEN", "t")
    url = gitops.open_pull_request(clone, "gitlab", "main", "skillship/acme", "T", "B")
    assert url == "https://mr/1"
    api = (
        "https://gitlab.example.com/api/v4/projects/acme%2Fsub%2Fplugins/merge_requests"
    )
    assert calls[0][0] == "GET" and calls[0][1].startswith(api + "?")
    assert calls[1] == (
        "POST",
        api,
        {
            "source_branch": "skillship/acme",
            "target_branch": "main",
            "title": "T",
            "description": "B",
            "remove_source_branch": True,
        },
    )


def test_ci_retitles_the_open_merge_request(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    from skillship import gitops

    git(tmp_path, "init", "-q", str(tmp_path / "c"))
    clone = tmp_path / "c"
    git(clone, "remote", "add", "origin", "https://gitlab.example.com/acme/plugins.git")
    calls = []

    def fake(url, method, data=None):
        calls.append((method, data))
        return [{"iid": 9, "project_id": 1, "source_project_id": 1, "web_url": "u"}]

    monkeypatch.setattr(gitops, "_gitlab", fake)
    monkeypatch.setitem(gitops.EXTRA_ENV, "GITLAB_TOKEN", "t")
    assert gitops.open_pull_request(clone, "gitlab", "main", "h", "T", "B") == "u"
    assert calls[1] == ("PUT", {"title": "T", "description": "B"})


# -- the branch of a pull or merge request ------------------------------------

HEAD = "skillship/acme"


@pytest.fixture
def proposed(
    distro: Path, target: Path, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, list[str]]:
    """The distro delivered once by pull request, and the descriptions `gh` received."""
    bodies: list[str] = []

    def fake(clone, forge, base, head, title, body):
        assert (forge, base, head) == ("github", "main", HEAD)
        bodies.append(body)
        return "https://pr/1"

    monkeypatch.setattr("skillship.deliver.gitops.open_pull_request", fake)
    write_profile(distro, "acme", profile(target, "    mode: pull-request\n"))
    assert run(distro, "lock", "acme") == 0
    commit(distro, "deliver by pull request")
    assert run(distro, "deliver", "acme") == 0
    return distro, bodies


def review(target: Path, tmp: Path, files: dict[str, str], message: str) -> Path:
    """Add a commit by another author to the open request's branch, as its reviewer would."""
    work = tmp / "review"
    if not work.exists():
        git(tmp, "clone", "-q", "-b", HEAD, str(target), str(work))
    git(work, "fetch", "-q", "origin")
    git(work, "reset", "-q", "--hard", f"origin/{HEAD}")
    for rel, text in files.items():
        (work / rel).parent.mkdir(parents=True, exist_ok=True)
        (work / rel).write_bytes(text.encode())
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", message, "--author", "Rae <rae@example.invalid>")
    git(work, "push", "-q", "origin", f"HEAD:{HEAD}")
    return work


def on_branch(target: Path) -> list[str]:
    """The subjects of the branch's commits, oldest first."""
    log = git(target, "log", "--reverse", "--format=%s", f"main..{HEAD}")
    return log.splitlines()


def test_commits_added_to_the_request_are_carried_over(
    proposed: tuple[Path, list[str]], target: Path, tmp_path: Path, capsys
):
    source, bodies = proposed
    review(
        target, tmp_path, {"README.md": "# ACME plugins\n\nBilling.\n"}, "docs: list"
    )
    review(target, tmp_path, {"docs/use.md": "Ask Rae.\n"}, "docs: say whom to ask")
    for n in (1, 2):  # the second one finds commits it carried over itself
        edit(source, DRAFT, f"fix(invoice-draft): change {n}")
        capsys.readouterr()
        assert run(source, "deliver", "acme") == 0
        out = capsys.readouterr().out
        assert "docs: list (Rae) from `skillship/acme`" in out
        assert on_branch(target)[1:] == ["docs: list", "docs: say whom to ask"]
    assert len(on_branch(target)) == 3  # one delivery, not one per run
    assert "change 2" in git(
        target,
        "show",
        f"{HEAD}:{KNOWLEDGE.replace('invoice-knowledge', 'invoice-draft')}",
    )
    assert git(target, "show", f"{HEAD}:docs/use.md") == "Ask Rae.\n"
    assert git(target, "log", "-1", "--format=%an", HEAD) == "Rae\n"
    assert "gpgsig" in git(target, "cat-file", "-p", HEAD)
    assert "carries over the commits you add to it" in bodies[-1]


def test_a_dry_run_names_the_commits_it_would_carry_over(
    proposed: tuple[Path, list[str]], target: Path, tmp_path: Path, capsys
):
    source, _ = proposed
    review(target, tmp_path, {"docs/use.md": "Ask Rae.\n"}, "docs: say whom to ask")
    before = git(target, "rev-parse", HEAD)
    capsys.readouterr()
    assert run(source, "deliver", "acme", "--dry-run") == 0
    out = capsys.readouterr().out
    assert "carries over" in out and "docs: say whom to ask (Rae)" in out
    assert KNOWLEDGE in out  # the stat is the delivery's, not the last commit's
    assert git(target, "rev-parse", HEAD) == before


def test_a_request_commit_to_a_delivered_file_stops_until_it_is_upstream(
    proposed: tuple[Path, list[str]], target: Path, tmp_path: Path, capsys
):
    source, _ = proposed
    gate = "ci/checks/readme.md"
    review(target, tmp_path, {"checks/README.md": "# Our checks\n"}, "docs: rename")
    before = git(target, "rev-parse", HEAD)
    assert run(source, "deliver", "acme") == 1
    err = capsys.readouterr().err
    assert "change files this delivery writes" in err
    assert "checks/README.md (modified)" in err and "--overwrite-branch" in err
    assert git(target, "rev-parse", HEAD) == before

    (source / gate).write_text("# Our checks\n", encoding="utf-8")
    commit(source, "docs: rename the checks")
    assert run(source, "deliver", "acme") == 0
    assert len(on_branch(target)) == 1  # nothing left of the commit to carry over
    assert git(target, "show", f"{HEAD}:checks/README.md") == "# Our checks\n"


def test_a_request_commit_to_the_record_stops(
    proposed: tuple[Path, list[str]], target: Path, tmp_path: Path, capsys
):
    source, _ = proposed
    doc = json.loads(git(target, "show", f"{HEAD}:.skillship.json"))
    del doc["distros"]["acme"]["files"][KNOWLEDGE]
    text = json_text(doc, sort_keys=True, ensure_ascii=True)
    review(target, tmp_path, {".skillship.json": text}, "chore: forget a file")
    assert run(source, "deliver", "acme") == 1
    assert ".skillship.json (modified)" in capsys.readouterr().err


def test_a_request_commit_that_no_longer_applies_stops(
    proposed: tuple[Path, list[str]], target: Path, tmp_path: Path, capsys
):
    source, _ = proposed
    review(target, tmp_path, {"README.md": "# Rae's plugins\n"}, "docs: retitle")
    recipient_commit(target, tmp_path, {"README.md": "# Everyone's plugins\n"})
    before = git(target, "rev-parse", HEAD)
    assert run(source, "deliver", "acme") == 1
    err = capsys.readouterr().err
    assert "does not apply to this delivery" in err
    assert "docs: retitle (Rae)\n    README.md\n" in err
    assert git(target, "rev-parse", HEAD) == before

    assert run(source, "deliver", "acme", "--overwrite-branch") == 0
    assert "discards" in capsys.readouterr().out
    assert len(on_branch(target)) == 1
    assert git(target, "show", f"{HEAD}:README.md") == "# Everyone's plugins\n"


def test_what_the_target_branch_holds_is_not_carried_over(
    proposed: tuple[Path, list[str]], target: Path, tmp_path: Path
):
    source, _ = proposed
    guide = {"docs/use.md": "Ask Rae.\n"}
    review(target, tmp_path, guide, "docs: say whom to ask")
    recipient_commit(
        target, tmp_path, guide
    )  # the same change, as a squash merge has it
    work = review(target, tmp_path, {"docs/faq.md": "None yet.\n"}, "docs: start a FAQ")
    git(work, "fetch", "-q", "origin")
    git(work, "merge", "-q", "--no-edit", "origin/main")
    git(work, "push", "-q", "origin", f"HEAD:{HEAD}")
    edit(source, DRAFT, "fix(invoice-draft): round the totals")
    assert run(source, "deliver", "acme") == 0
    assert on_branch(target)[1:] == ["docs: start a FAQ"]
    assert git(target, "merge-base", "main", HEAD) == git(target, "rev-parse", "main")


def test_a_merge_resolved_by_hand_is_pointed_out(
    proposed: tuple[Path, list[str]], target: Path, tmp_path: Path, capsys
):
    source, _ = proposed
    work = review(target, tmp_path, {"docs/use.md": "Ask Rae.\n"}, "docs: contact")
    recipient_commit(target, tmp_path, {"docs/faq.md": "None yet.\n"})
    git(work, "fetch", "-q", "origin")
    git(work, "merge", "-q", "--no-commit", "origin/main")
    (work / "docs/use.md").write_bytes(b"Ask Rae or Kim.\n")  # in neither parent
    git(work, "add", "-A")
    git(work, "commit", "-q", "-m", "Merge main")
    git(work, "push", "-q", "origin", f"HEAD:{HEAD}")
    assert run(source, "deliver", "acme") == 0
    out = capsys.readouterr().out
    assert "Merge main (Test) merged by hand on `skillship/acme` is not carried" in out
    assert on_branch(target)[1:] == ["docs: contact"]


def test_a_request_commit_to_a_delivered_entry_is_pointed_out(
    proposed: tuple[Path, list[str]], target: Path, tmp_path: Path, capsys
):
    source, _ = proposed
    market = ".claude-plugin/marketplace.json"
    doc = json.loads(git(target, "show", f"{HEAD}:{market}"))
    doc["plugins"][-1]["category"] = "finance"
    review(target, tmp_path, {market: json_text(doc)}, "chore: add a category")
    assert run(source, "deliver", "acme") == 0
    assert (
        "entry of `acme-billing`; a delivery after the merge" in capsys.readouterr().out
    )
    doc = json.loads(git(target, "show", f"{HEAD}:{market}"))
    assert doc["plugins"][-1]["category"] == "finance"


def test_a_commit_added_during_the_delivery_is_not_overwritten(
    proposed: tuple[Path, list[str]],
    target: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys,
):
    source, _ = proposed

    def late(*args):
        review(target, tmp_path, {"docs/use.md": "Ask Rae.\n"}, "docs: late")

    monkeypatch.setattr("skillship.deliver._gate", late)
    assert run(source, "deliver", "acme") == 1
    assert "changed while the delivery was prepared" in capsys.readouterr().err
    assert on_branch(target)[1:] == ["docs: late"]
