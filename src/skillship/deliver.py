"""Deliver a distro into a recipient's git repository: one signed commit, pushed or proposed.

`deliver` clones the target branch and applies the delivery to the clone by
ownership class, the same three classes `.skillship.json` records:

| Class    | Paths                                              | On delivery |
| -------- | -------------------------------------------------- | ----------- |
| `owned`  | shipped skill files, generated `plugin.json` and README, owned target files | Replaced; removed when they stop shipping; drift-checked |
| `seeded` | seeded target files, a `.gitlab-ci.yml` it creates | Created when missing, never overwritten; a newer source is announced |
| `merged` | `.claude-plugin/marketplace.json`                  | Only the delivered plugins' entries are added, updated or removed |

Everything else in the target repo is never written. Before applying, every
`owned` file whose content differs from the last delivery's record is drift: the
recipient changed it, and `deliver` stops until it is merged back with
`skillship drift` or discarded with `--overwrite`.

A target repo can receive several distros, from one source repo or from
several: `.skillship.json` holds one record per distro, and a delivery reads
and writes its own. Every `owned` file and every plugin belongs to one distro;
a delivery that would write a file or a plugin of another distro's record
stops.

When the source template of a `seeded` file changed since the recipient last
heard of it, the delivery commit, and the pull or merge request, carry a patch
from that version to the new one, for the recipient to apply if they want it.
The record's `source-sha256` names the version announced last, so each change is
announced once.

In `pull-request` and `merge-request` mode the delivery replaces the one on the
branch `skillship/<distro>`. The commits others added to that branch are carried
over onto the new delivery, and `deliver` stops when one of them no longer
applies or changes a delivered file, so a reviewer's work is never lost
silently; `--overwrite-branch` discards them.

After committing, `deliver` runs each target-file set's `gate`, so a delivery
that would fail the recipient's checks is never pushed. The gate runs in the
source repo and reads the clone as data (`{target}`): nothing of the
recipient's runs on the sender's machine, where the sender's credentials and
signing key are.
"""

from __future__ import annotations

import hashlib
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from skillship import ci, config, gitops, lockfile
from skillship import profile as profile_mod
from skillship.build import (
    ALLOW,
    RECORD,
    DeliveredFile,
    canonical_json,
    delivered,
    json_bytes,
    json_text,
    normalized,
)
from skillship.errors import SkillshipError
from skillship.layout import MANIFEST, MARKETPLACE, Layout
from skillship.profile import Profile
from skillship.source import SourceRepo

GITLAB_CI = ".gitlab-ci.yml"
_BODY_LIMIT = 60_000  # GitHub caps a PR description at 65,536 characters
_SEMVER = re.compile(r"(\d+)\.(\d+)\.(\d+)")
_CONVENTIONAL = re.compile(r"(?P<type>[a-z]+)(?:\((?P<scope>[^)]*)\))?(?P<bang>!)?: ")
_REFERENCE = re.compile(r"(?<![\w/])([#!])(\d+)\b")
_SUBJECT_LIMIT = 100  # the header length commitlint's conventional preset allows
_CHANGES_LIMIT = 50  # source commits a message lists; the rest are counted


class Aside(str):
    """A listed source commit whose own scope names only skills the delivery leaves out.

    It touched a delivered file on the way, so it is listed, rescoped to the
    delivered skills it touched, and never heads the delivery while another
    commit is listed.
    """


@dataclass
class Delivery:
    """Everything one `git` target receives, but `.skillship.json`."""

    files: dict[str, DeliveredFile]
    layout: Layout
    plugins: list[str]
    gates: list[tuple[str, str]]  # (set, command)


@dataclass
class Drifted:
    path: str
    change: str  # modified | deleted


@dataclass
class SeededUpdate:
    """A seeded file whose source template changed since the recipient last heard of it."""

    path: str  # in the target repo
    source: str  # the template in the source repo
    patch: (
        bytes | None
    )  # from the version announced last; None when it cannot be rebuilt


@dataclass
class Announcement:
    """A target file the recipient already had, with the text they are shown for it."""

    path: str  # in the target repo
    source: str  # the announced file in the source repo
    text: bytes


@dataclass
class Outcome:
    lines: list[str] = field(default_factory=list)
    seeded: list[SeededUpdate] = field(default_factory=list)
    announced: list[Announcement] = field(default_factory=list)

    def say(self, line: str) -> None:
        self.lines.append(line)


def delivery(
    repo: SourceRepo, profile: Profile, lock: dict[str, Any], target: dict[str, Any]
) -> Delivery:
    """What `target` receives: the delivered files in its layout, with its target files.

    Target files go into a marketplace only, and those restricted to a forge
    into a target on that forge.
    """
    forge = config.forge_of(target)
    layout = target["layout"]
    lock = lockfile.view(lock, layout)
    files = delivered(repo, profile, lock)
    gates = []
    sets = (lock.get("target-files") or {}) if layout.is_marketplace else {}
    for name, spec in sets.items():
        for entry in spec.get("files", []):
            if entry.get("forge") and entry["forge"] != forge:
                continue
            path = entry["path"]
            parts = (
                entry["from"] if isinstance(entry["from"], list) else [entry["from"]]
            )
            announce = entry.get("announce")
            _check_path(path)
            if path in files or path == RECORD:
                raise SkillshipError(
                    f"target file `{path}` of set `{name}` lands on a delivered file"
                )
            for src in [*parts, *([announce] if announce else [])]:
                if not repo.is_tracked_file(src):
                    raise SkillshipError(
                        f"the lock delivers `{src}` as `{path}`, which is no file of the source repo"
                    )
            if (len(parts) > 1 or announce) and entry["ownership"] != "seeded":
                raise SkillshipError(
                    f"the lock joins files into or announces `{path}`, which is not seeded"
                )
            mode = int(entry["mode"], 8) if entry.get("mode") else repo.mode(parts[0])
            data = b"".join(normalized((repo.root / p).read_bytes()) for p in parts)
            files[path] = DeliveredFile(
                data,
                mode,
                entry["ownership"],
                " + ".join(parts),
                tuple(parts),
                announce,
            )
        if spec.get("gate"):
            gates.append((name, spec["gate"]))
    plugins = [p["name"] for p in lock.get("plugins", [])]
    return Delivery(files, layout, plugins, gates)


def last_source(repo: SourceRepo, record: dict[str, Any]) -> str | None:
    """The source commit a record names, when it can be trusted; else None.

    The record is the recipient's to edit, so its commit counts only when it is
    a full object id of this source repo, and an ancestor of what is delivered
    now: never a ref, an option, or an unrelated commit.
    """
    if record.get("dirty"):
        return None
    name, _, sha = str(record.get("source", "")).rpartition("@")
    if (
        name != repo.name()
        or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", sha)
        or not gitops.has_commit(repo.root, sha)
        or gitops.run(
            repo.root, "git", "merge-base", "--is-ancestor", sha, "HEAD", check=False
        ).returncode
        != 0
    ):
        return None
    return sha


def source_changes(
    repo: SourceRepo,
    profile: Profile,
    record: dict[str, Any],
    sha: str,
    changed: str,
    new: Delivery,
    previous: Delivery | None,
) -> list[str]:
    """The subjects of the source commits behind this delivery, oldest first.

    Those since the last delivery that touched the source file of a delivered
    file this delivery adds, changes or removes (`changed`, as `git diff
    --name-status` prints it). When files come or go, a commit that touched
    the profile counts too: a changed `include:` is then the likely reason.
    Only subjects, never a body, which is written for the source repo's
    readers. Empty when the last delivery's commit is unknown, or when no
    source commit explains the change (generated files only).
    """
    last = last_source(repo, record)
    if not last:
        return []
    paths: set[str] = set()
    comes_or_goes = False
    for line in changed.splitlines():
        status, _, path = line.partition("\t")
        comes_or_goes |= status in ("A", "D")
        for made in (new, previous):
            f = made.files.get(path) if made else None
            if f:
                paths.update(f.parts or ([f.source] if f.source else []))
    if not paths:
        return []
    if comes_or_goes:
        paths.add(f"distros/{profile.name}/distro.yaml")
    # every commit of the range with the files it touched, filtered here: the
    # paths of a large delivery do not fit a command line
    done = gitops.run(
        repo.root, "git", "-c", "core.quotePath=false", "log", "--no-merges",
        "--reverse", "--no-renames", "--name-only", "--format=%x01%s", f"{last}..{sha}",
        check=False,
    )  # fmt: skip
    if done.returncode != 0:
        return []
    name = repo.name()
    owner = _owners(repo)
    owned = (owner(f.source) for f in new.files.values() if f.source)
    shipped = {o for o in owned if o} | set(new.plugins)
    known = {s.name for s in repo.skills.values()} | set(repo.plugin_names())
    changes: list[str] = []
    for entry in done.stdout.split("\x01")[1:]:
        subject, *touched = entry.splitlines()
        hit = paths.intersection(touched)
        if subject.strip() and hit:
            # `#12` would link to the target repo's issue 12, not the source repo's
            subject = _REFERENCE.sub(rf"{name}\1\2", subject.strip())
            changes.append(_rescoped(subject, known, shipped, hit, owner))
    return changes


def _owners(repo: SourceRepo) -> Callable[[str], str | None]:
    """A function from a source path to the skill, else the plugin, it belongs to."""
    skills = [
        (repo.rel(s.path) + "/", s.name)
        for s in repo.skills.values()
        if not s.is_shared
    ]

    def owner(path: str) -> str | None:
        for prefix, skill in skills:
            if path.startswith(prefix):
                return skill
        parts = path.split("/")
        return parts[1] if len(parts) > 2 and parts[0] == "plugins" else None

    return owner


def _rescoped(
    subject: str,
    known: set[str],
    shipped: set[str],
    hit: set[str],
    owner: Callable[[str], str | None],
) -> str:
    """`subject`, unless its scope names only skills or plugins this delivery leaves out.

    Such a commit is listed for a delivered file it touched on the way, so its
    scope becomes the delivered skills of those files, and it comes back as an
    `Aside`: the target's reader is never told of a skill they do not receive.
    """
    m = _CONVENTIONAL.match(subject)
    scope = {t.strip() for t in (m["scope"] or "").split(",")} - {""} if m else set()
    if not m or not scope or not scope <= known or scope & shipped:
        return subject
    ours = sorted({o for o in map(owner, hit) if o in shipped})
    scoped = f"({', '.join(ours)})" if ours else ""
    return Aside(f"{m['type']}{scoped}{m['bang'] or ''}: {subject[m.end() :]}")


def headline(changes: list[str]) -> str:
    """The subject of a delivery that brings `changes`: the weightiest one, and how many more."""

    def rank(subject: str) -> int:
        if isinstance(subject, Aside):
            return -1  # heads the delivery only when nothing else is listed
        m = _CONVENTIONAL.match(subject)
        if not m:
            return 0
        return 4 if m["bang"] else {"feat": 3, "fix": 2}.get(m["type"], 1)

    lead = max(reversed(changes), key=rank)  # the newest among equals
    more = f" (+{len(changes) - 1} more)" if len(changes) > 1 else ""
    room = _SUBJECT_LIMIT - len(more)
    if len(lead) > room:
        lead = lead[: room - 1].rstrip() + "…"
    return lead + more


def change_list(changes: list[str]) -> str:
    """`changes` as a list, for a commit message and a PR/MR description alike."""
    lines = [f"- {c}" for c in changes[:_CHANGES_LIMIT]]
    if len(changes) > _CHANGES_LIMIT:
        lines.append(f"- … and {len(changes) - _CHANGES_LIMIT} more")
    return "\n".join(lines) + "\n"


def base_delivery(
    repo: SourceRepo,
    profile: Profile,
    record: dict[str, Any],
    target: dict[str, Any],
    where: Path,
) -> tuple[SourceRepo, Delivery] | None:
    """The source repo at the commit a record names, and the delivery it made; None when unknown.

    `where` receives a worktree of that commit; `remove_worktree` takes it away.
    The commit counts only as `last_source` says, so never one picked for what
    its delivery held.
    """
    sha = last_source(repo, record)
    if not sha:
        return None
    gitops.git(repo.root, "worktree", "add", "--quiet", "--detach", str(where), sha)
    try:
        base_repo = SourceRepo(where)
        base_profile = profile_mod.load(where, profile.name)
        lock, _ = lockfile.load(where, profile.name)
        then = [
            t
            for t in config.git_targets(base_profile)
            if t["url"] == target["url"] and t.get("branch") == target.get("branch")
        ]
        if not then:
            return None  # the distro had no such target then
        return base_repo, delivery(base_repo, base_profile, lock, then[0])
    except SkillshipError:
        return None  # the commit lacks the distro, or holds a profile or lock this version cannot read


def remove_worktree(repo: SourceRepo, where: Path) -> None:
    if where.exists():
        gitops.git(repo.root, "worktree", "remove", "--force", str(where), check=False)
        gitops.git(repo.root, "worktree", "prune", check=False)


def _check_path(path: str) -> None:
    p = PurePosixPath(path)
    if (
        not p.parts
        or p.is_absolute()
        or ".." in p.parts
        # Windows reads `.GIT`, `.git.` and `.git ` as `.git`
        or any(part.lower().rstrip(". ") == ".git" for part in p.parts)
    ):
        raise SkillshipError(f"`{path}` leaves the target repo")


def inside(clone: Path, path: str) -> Path:
    """`clone / path`, refused when it leaves the clone or passes through a symlink.

    The clone is the recipient's repository, so any component of a delivered
    path may be a symlink the recipient committed; following it would let a
    delivery read, write or delete files anywhere on this machine.
    """
    _check_path(path)
    current = clone
    for part in PurePosixPath(path).parts:
        current = current / part
        if current.is_symlink():
            raise SkillshipError(
                f"`{path}` passes through a symlink in the target repo; "
                "skillship does not follow symlinks there"
            )
    resolved = current.resolve()
    if not resolved.is_relative_to(clone.resolve()) or resolved.is_relative_to(
        (clone / ".git").resolve()  # also an alias, such as an 8.3 short name
    ):
        raise SkillshipError(f"`{path}` leaves the target repo")
    return current


def read_records(clone: Path) -> dict[str, dict[str, Any]]:
    """The record of every distro delivered into the clone, by distro name.

    A record written before a target could hold several distros is one record
    at the top level, named by its `distro` key.
    """
    path = inside(clone, RECORD)
    if not path.is_file():
        return {}
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SkillshipError(f"the target's {RECORD} is not valid JSON: {exc}") from exc
    bad = SkillshipError(f"the target's {RECORD} is not a skillship record")
    if not isinstance(doc, dict):
        raise bad
    if "distros" in doc:
        records = doc["distros"]
        if not isinstance(records, dict):
            raise bad
    else:
        doc = dict(doc)
        records = {doc.pop("distro", None): doc}
    for name, record in records.items():
        if (
            not isinstance(name, str)
            or not isinstance(record, dict)
            or not isinstance(record.get("files"), dict)
        ):
            raise bad
    return records


def read_record(repo: SourceRepo, clone: Path, name: str) -> dict[str, Any]:
    """The record of distro `name` in the clone; empty before its first delivery there.

    A record of that name written from another source repo is another distro
    that happens to share the name. It is told apart by its source commit, which
    this source repo then lacks, so a renamed source repo keeps its record.
    """
    record = read_records(clone).get(name, {})
    other, _, sha = str(record.get("source", "")).rpartition("@")
    if other and other != repo.name() and not gitops.has_commit(repo.root, sha):
        raise SkillshipError(
            f"the target holds a distro `{name}` delivered from `{other}`, not from "
            f"`{repo.name()}`; a target tells its distros apart by name, so give "
            "this one another name"
        )
    return record


def write_record(clone: Path, name: str, record: dict[str, Any]) -> None:
    """Set the record of distro `name`; the other distros' records stay as they are."""
    records = read_records(clone)
    records[name] = record
    inside(clone, RECORD).write_bytes(
        json_text({"distros": records}, sort_keys=True, ensure_ascii=True).encode()
    )


def check_shared_target(clone: Path, name: str, new: Delivery) -> None:
    """Refuse a delivery that would write a file or a plugin of another distro's record."""
    for other, record in sorted(read_records(clone).items()):
        if other == name:
            continue
        plugins = sorted(set(new.plugins) & set(record.get("plugins") or []))
        if plugins:
            raise SkillshipError(
                f"the target holds plugin `{plugins[0]}` as delivered by distro "
                f"`{other}`; a plugin is delivered by one distro"
            )
        for path, f in sorted(new.files.items()):
            theirs = record["files"].get(path)
            if (
                f.ownership == "owned"
                and isinstance(theirs, dict)
                and theirs.get("ownership") in ("owned", "seeded", "merged")
            ):
                raise SkillshipError(
                    f"`{path}` belongs to the delivery of distro `{other}` in the "
                    "target; a file is delivered by one distro. Leave it out of "
                    f"`{name}`: `files.exclude` for a skill's file, "
                    "`target-files: {<set>: false}` for a target file."
                )


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def content_hash(path: str, data: bytes) -> str:
    """The hash `.skillship.json` records: a `plugin.json`'s without its `version`.

    The recipient may version a delivered plugin; raising the version is no change
    to merge back, and `deliver` keeps it.
    """
    if path == MANIFEST or path.endswith("/" + MANIFEST):
        try:
            manifest = json.loads(data)
        except ValueError:
            return sha256(data)
        if isinstance(manifest, dict):
            manifest.pop("version", None)
            return sha256(canonical_json(manifest))
    return sha256(data)


def drift(clone: Path, record: dict[str, Any]) -> list[Drifted]:
    """The `owned` files of the last delivery the recipient changed or deleted since."""
    out = []
    for path, meta in sorted(record.get("files", {}).items()):
        if meta.get("ownership") != "owned":
            continue
        _check_path(path)
        file = inside(clone, path)
        if not file.is_file():
            out.append(Drifted(path, "deleted"))
        elif content_hash(path, normalized(file.read_bytes())) != meta.get("sha256"):
            out.append(Drifted(path, "modified"))
    return out


def _taken_back(clone: Path, d: Drifted, new: Delivery) -> bool:
    """Whether the new delivery already holds the recipient's change, so nothing is lost."""
    f = new.files.get(d.path)
    if d.change == "deleted":
        return f is None
    if f is None:
        return False
    theirs = normalized(inside(clone, d.path).read_bytes())
    return content_hash(d.path, f.data) == content_hash(d.path, theirs)


def deliver_git(
    repo: SourceRepo,
    profile: Profile,
    lock: dict[str, Any],
    lock_digest: str,
    target: dict[str, Any],
    *,
    dry_run: bool = False,
    overwrite: list[str] | None = None,
    overwrite_branch: bool = False,
) -> Outcome:
    """Deliver into one `git` target, with the CI credentials when they are set (see `ci`)."""
    with ci.credentials(target["url"], config.forge_of(target)) as ci_ident:
        # the CI identity and key come last, so they win over the source repo's
        ident = identity(repo.root) + (ci_ident or [])
        return _deliver_git(
            repo,
            profile,
            lock,
            lock_digest,
            target,
            dry_run,
            overwrite,
            overwrite_branch,
            ident,
        )


def _deliver_git(
    repo: SourceRepo,
    profile: Profile,
    lock: dict[str, Any],
    lock_digest: str,
    target: dict[str, Any],
    dry_run: bool,
    overwrite: list[str] | None,
    overwrite_branch: bool,
    ident: list[str],
) -> Outcome:
    out = Outcome()
    forge = config.forge_of(target)
    mode = target.get("mode", "push")
    if mode == "pull-request" and forge != "github":
        raise SkillshipError(
            f"{target['url']}: `mode: pull-request` needs a GitHub target (`forge: github`)"
        )
    if mode == "merge-request" and forge != "gitlab":
        raise SkillshipError(
            f"{target['url']}: `mode: merge-request` needs a GitLab target (`forge: gitlab`)"
        )
    sha, dirty = repo.head()
    if not sha:
        raise SkillshipError("the source repo has no commit to deliver from")
    if dirty and not dry_run:
        raise SkillshipError(
            "the source repo has uncommitted changes -- commit them first, so the "
            "delivery records a source commit that reproduces it"
        )
    source = f"{repo.name()}@{sha}"
    new = delivery(repo, profile, lock, target)

    tmp = Path(tempfile.mkdtemp(prefix="skillship-"))
    try:
        clone = tmp / "target"
        branch = gitops.clone(target["url"], target.get("branch"), clone)
        old = read_record(repo, clone, profile.name)
        check_shared_target(clone, profile.name, new)
        drifted = [
            d
            for d in drift(clone, old)
            if d.path not in (overwrite or []) and not _taken_back(clone, d, new)
        ]
        if drifted:
            lines = [f"  {d.path} ({d.change})" for d in drifted]
            raise SkillshipError(
                f"{target['url']}: the recipient changed delivered files since the last delivery:\n"
                + "\n".join(lines)
                + f"\nRun `skillship drift {profile.name}` to merge the changes back into "
                "the source, or discard them with `--overwrite PATH`."
            )
        # Which files to remove, and which marketplace entries to drop, comes from
        # the last delivery as rebuilt from the source, never from the record alone:
        # anyone with write access to the target can edit `.skillship.json`, and a
        # forged entry must not make a signed delivery delete the recipient's files.
        base = base_delivery(repo, profile, old, target, tmp / "base") if old else None
        record = _apply(
            repo, sha, clone, profile, new, old, forge, out, base[1] if base else None
        )
        record.update({"source": source, "lock-digest": lock_digest})
        write_record(clone, profile.name, record)

        gitops.git(clone, "add", "-A")
        # the executable bit, also where the file system has none (Windows)
        for path, meta in record["files"].items():
            f = new.files.get(path)
            written = meta["ownership"] == "owned" or path not in old.get("files", {})
            if f and f.mode & 0o111 and written:
                gitops.git(clone, "update-index", "--chmod=+x", "--", path)
        changed = gitops.git(
            clone, "-c", "core.quotePath=false", "diff", "--cached", "--name-status",
            "--no-renames", "--", ".", f":!{RECORD}",
        )  # fmt: skip
        if not changed.strip() and record["files"] == old.get("files"):
            out.say(f"{target['url']}: up to date, nothing to deliver")
            return out
        changes = (
            source_changes(
                repo, profile, old, sha, changed, new, base[1] if base else None
            )
            if target.get("commit-message", "changes") == "changes"
            else []
        )
        _commit(
            clone,
            profile,
            source,
            changed,
            changes,
            out.seeded,
            out.announced,
            sign=not dry_run,
            ident=ident,
        )
        delivered_commit = gitops.git(clone, "rev-parse", "HEAD").strip()
        head = "" if mode == "push" else f"skillship/{profile.name}"
        seen = gitops.fetch_head(clone, branch, head) if head else ""
        if seen:
            _carry_over(
                clone,
                profile.name,
                target["url"],
                record,
                head,
                discard=overwrite_branch,
                sign=not dry_run,
                ident=ident,
                out=out,
            )
        for name, command in new.gates:
            _gate(repo.root, clone, name, command, f"origin/{branch}")
        stat = gitops.git(
            clone, "show", "--stat=1000", "--stat-graph-width=20", "--format=",
            delivered_commit,
        ).rstrip()  # fmt: skip
        said = [f"  {line}" for line in change_list(changes).splitlines()]
        if dry_run:
            out.say(f"{target['url']}: would deliver to `{branch}` ({mode}):")
            out.lines += said + stat.splitlines()
            return out
        _push(clone, profile, target, forge, branch, head, seen, source, changes, out)
        out.lines += said + stat.splitlines()
        return out
    finally:
        remove_worktree(repo, tmp / "base")
        rmtree(tmp)


def _apply(
    repo: SourceRepo,
    sha: str,
    clone: Path,
    profile: Profile,
    new: Delivery,
    old: dict[str, Any],
    forge: str | None,
    out: Outcome,
    previous: Delivery | None,
) -> dict[str, Any]:
    """Write the delivery into the clone; returns the new record (without its header).

    `previous` is the last delivery as rebuilt from the source; only its files
    are removed when they no longer ship.
    """
    old_files: dict[str, dict[str, Any]] = old.get("files", {})
    files = dict(new.files)
    _bump_versions(clone, profile, new, files, old_files, out)
    record: dict[str, Any] = {"files": {}}

    for path, f in sorted(files.items()):
        target = inside(clone, path)
        if f.ownership == "owned":
            mine = path in old_files
            if (
                not mine
                and target.is_file()
                and normalized(target.read_bytes()) != f.data
            ):
                out.say(f"  `{path}` was the recipient's and is replaced")
            _write(target, f)
            record["files"][path] = {
                "ownership": "owned",
                "sha256": content_hash(path, f.data),
            }
        elif f.ownership == "seeded":
            seeded = old_files.get(path, {})
            if seeded.get("ownership") == "seeded":
                entry = dict(seeded)
                announced = entry.get("source-sha256", entry.get("sha256"))
                if f.source and announced != sha256(f.data):
                    entry["source-sha256"] = sha256(f.data)
                    patch = _seeded_patch(repo, path, f, entry, old)
                    if patch != b"":  # b"": back at the seeded version, nothing to take
                        out.seeded.append(SeededUpdate(path, f.source, patch))
                        out.say(
                            f"  seeded `{path}` has a newer template in the source "
                            f"(`{f.source}`); the delivery carries the "
                            + ("patch" if patch else "news")
                            + " for the recipient"
                        )
                record["files"][path] = entry
            elif target.exists():
                out.say(f"  `{path}` exists in the target and is left as it is")
                if f.announce:
                    text = normalized((repo.root / f.announce).read_bytes())
                    entry = {"ownership": "announced", "sha256": sha256(text)}
                    if seeded != entry:
                        out.announced.append(Announcement(path, f.announce, text))
                        out.say(
                            f"  the delivery shows the recipient `{f.announce}` "
                            f"for their own `{path}`"
                        )
                    record["files"][path] = entry
            else:
                _write(target, f)
                record["files"][path] = {
                    "ownership": "seeded",
                    "sha256": sha256(f.data),
                    "seeded-from": sha,
                }
        else:  # merged
            listed = previous.plugins if previous else []
            data = _merge_marketplace(target, f.data, listed)
            _write(target, DeliveredFile(data, f.mode, "merged"))
            record["files"][path] = {"ownership": "merged", "sha256": sha256(data)}

    for path, meta in sorted(old_files.items()):
        if path in files:
            continue
        if meta.get("ownership") == "owned":
            if previous is None or path not in previous.files:
                out.say(
                    f"  `{path}` no longer ships, but the source does not confirm an "
                    "earlier delivery wrote it; left in place"
                )
                continue
            inside(clone, path).unlink(missing_ok=True)
            _prune_dirs(clone, inside(clone, path).parent)
        elif meta.get("ownership") == "seeded" and path == GITLAB_CI:
            record["files"][path] = meta

    if forge == "gitlab":
        _gitlab_include(clone, files, old_files, record, out)
    if new.plugins:
        record["plugins"] = sorted(new.plugins)
    return record


def _write(target: Path, f: DeliveredFile) -> None:
    if target.is_symlink():
        target.unlink()
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(f.data)
    if f.mode & 0o111:
        target.chmod(target.stat().st_mode | 0o111)


def _prune_dirs(clone: Path, d: Path) -> None:
    while d != clone and d.is_dir() and not any(d.iterdir()):
        d.rmdir()
        d = d.parent


def _merge_marketplace(target: Path, ours: bytes, previous: list[str]) -> bytes:
    """The recipient's `marketplace.json` with the delivered plugins' entries set.

    Entries of plugins an earlier delivery listed and this one does not are
    removed; every other entry and field stays the recipient's.
    """
    mine = json.loads(ours)
    if not target.is_file():
        return ours
    try:
        theirs = json.loads(target.read_text(encoding="utf-8"))
    except ValueError as exc:
        raise SkillshipError(
            f"the target's {MARKETPLACE} is not valid JSON: {exc}"
        ) from exc
    if not isinstance(theirs, dict) or not isinstance(theirs.get("plugins", []), list):
        raise SkillshipError(f"the target's {MARKETPLACE} has no `plugins` list")
    entries = {e["name"]: e for e in mine["plugins"]}
    drop = set(previous) | set(entries)
    kept = [
        e
        for e in theirs.get("plugins", [])
        if not (isinstance(e, dict) and e.get("name") in drop)
    ]
    theirs["plugins"] = kept + [entries[n] for n in sorted(entries)]
    for key in ("name", "owner"):
        theirs.setdefault(key, mine[key])
    # the marketplaces the delivered plugins depend on, added to the recipient's
    # own; none is taken away, since a plugin of theirs may need it
    allowed = theirs.get(ALLOW)
    allowed = list(allowed) if isinstance(allowed, list) else []
    allowed += [m for m in mine.get(ALLOW, []) if m not in allowed]
    if allowed:
        theirs[ALLOW] = allowed
    return json_bytes(theirs)


def _bump_versions(
    clone: Path,
    profile: Profile,
    new: Delivery,
    files: dict[str, DeliveredFile],
    previous: dict[str, Any],
    out: Outcome,
) -> None:
    """Keep the version of a plugin the recipient versions, raised by a patch when its files change."""
    for plugin in new.plugins:
        rel = new.layout.plugin_file(plugin, MANIFEST)
        current = inside(clone, rel)
        if not current.is_file() or rel not in files:
            continue
        try:
            version = json.loads(current.read_text(encoding="utf-8")).get("version")
        except ValueError:
            continue
        if not isinstance(version, str) or not _SEMVER.fullmatch(version):
            continue
        manifest = json.loads(files[rel].data)
        if profile.version == "bump-patch" and _plugin_changed(
            clone, new, plugin, files, rel, previous
        ):
            major, minor, patch = (int(x) for x in version.split("."))
            manifest["version"] = f"{major}.{minor}.{patch + 1}"
            out.say(f"  {plugin}: version {version} -> {manifest['version']}")
        else:
            manifest["version"] = version
        f = files[rel]
        files[rel] = DeliveredFile(json_bytes(manifest), f.mode, f.ownership, f.source)


def _plugin_changed(
    clone: Path,
    new: Delivery,
    plugin: str,
    files: dict[str, DeliveredFile],
    manifest: str,
    previous: dict[str, Any],
) -> bool:
    prefix = new.layout.plugin_file(plugin, "")
    ours = {p: f for p, f in files.items() if p.startswith(prefix) and p != manifest}
    for path, f in ours.items():
        target = inside(clone, path)
        if not target.is_file() or normalized(target.read_bytes()) != f.data:
            return True
    # a file of the last delivery that stops shipping is removed: a change too
    return any(
        path.startswith(prefix)
        and path not in ours
        and path != manifest
        and meta.get("ownership") == "owned"
        and inside(clone, path).is_file()
        for path, meta in previous.items()
    )


def _gitlab_include(
    clone: Path,
    files: dict[str, DeliveredFile],
    old_files: dict[str, Any],
    record: dict[str, Any],
    out: Outcome,
) -> None:
    """Make GitLab run delivered CI job files: create `.gitlab-ci.yml`, or say what to add."""
    jobs = sorted(p for p in files if re.fullmatch(r"\.gitlab/ci/[^/]+\.ya?ml", p))
    if not jobs:
        return
    ci = inside(clone, GITLAB_CI)
    if not ci.exists():
        text = "include:\n" + "".join(f"  - local: {j}\n" for j in jobs)
        _write(ci, DeliveredFile(text.encode(), 0o644, "seeded"))
        record["files"][GITLAB_CI] = {
            "ownership": "seeded",
            "sha256": sha256(text.encode()),
        }
        return
    if old_files.get(GITLAB_CI, {}).get("ownership") == "seeded":
        record["files"][GITLAB_CI] = old_files[GITLAB_CI]
    text = ci.read_text(encoding="utf-8", errors="replace")
    missing = [j for j in jobs if j not in text]
    if missing:
        out.say(
            f"  {GITLAB_CI} is the recipient's; add this so GitLab runs the delivered jobs:\n"
            "    include:\n"
            + "".join(f"      - local: {j}\n" for j in missing).rstrip()
        )


# The identity and signing settings a delivery commit takes from the source repo.
# The clone lives in a temporary directory, where a git configuration that
# differs by directory (`includeIf "gitdir:..."`) would not apply, so the commit
# is signed and authored as a commit in the source repo would be.
IDENTITY_KEYS = (
    "user.name", "user.email", "user.signingkey", "gpg.format", "gpg.program",
    "gpg.ssh.program", "gpg.openpgp.program", "gpg.x509.program",
)  # fmt: skip


def identity(source_root: Path) -> list[str]:
    """`-c key=value` arguments carrying the source repo's identity and signing settings."""
    out = []
    for key in IDENTITY_KEYS:
        value = gitops.git(source_root, "config", "--get", key, check=False).strip()
        if value:
            out += ["-c", f"{key}={value}"]
    return out


def _seeded_patch(
    repo: SourceRepo,
    path: str,
    f: DeliveredFile,
    entry: dict[str, Any],
    old: dict[str, Any],
) -> bytes | None:
    """The patch of `path` from the version originally seeded to the template `f`.

    The base is the seeded version, not the one announced last, because the
    recipient's history surely holds it, whether or not they applied an earlier
    patch: `git apply -3` finds it there by the patch's `index` line and merges
    three-way. It is the template at the commit the file was seeded from (for a
    record older than `seeded-from`, at the last delivery's commit), checked
    against the recorded hash; None when it cannot be rebuilt.
    """
    candidates = [
        entry.get("seeded-from"),
        str(old.get("source", "")).rpartition("@")[2],
    ]
    for sha in filter(None, candidates):
        if not gitops.has_commit(repo.root, sha):
            continue
        parts = f.parts or ((f.source,) if f.source else ())
        seeded = _at_commit(repo, sha, parts)
        if seeded is not None and sha256(seeded) == entry.get("sha256"):
            return gitops.patch(path, seeded, f.data)
    return None


def _at_commit(repo: SourceRepo, sha: str, parts: tuple[str, ...]) -> bytes | None:
    """The source files `parts` at commit `sha`, joined; None when one is missing there."""
    if not parts:
        return None
    out = b""
    for part in parts:
        done = gitops.run_bytes(repo.root, "git", "show", f"{sha}:{part}")
        if done.returncode != 0:
            return None
        out += normalized(done.stdout)
    return out


def seeded_notes(updates: list[SeededUpdate], source: str, *, markdown: bool) -> str:
    """The section of a commit message or PR/MR description that announces `updates`."""
    if not updates:
        return ""
    name = source.rpartition("@")[0]
    parts = [
        "## Seeded files with a newer template"
        if markdown
        else "Seeded files with a newer template",
        "",
        (
            "These files were seeded by an earlier delivery and are yours: skillship "
            f"never changes them. Their template in {name} changed since. Each patch "
            "below goes from the version originally seeded into your repository to "
            "the template as it is now, so it may repeat changes announced before."
        ),
        "",
        (
            "To take a change, save its patch to a file and run `git apply -3 <file>` "
            "in your repository. `-3` makes a three-way merge against the originally "
            "seeded version, which your repository's history holds (the patch's "
            "`index` line names it): git compares your file and the new template each "
            "with that version, keeps your edits, and takes the template's changes "
            "where they touch other lines; a change you took from an earlier patch "
            "counts as yours and is not applied twice. Where your file and the "
            "template changed the same or adjacent lines, it leaves conflict markers "
            "for you to resolve."
        ),
    ]
    for u in updates:
        parts += [
            "",
            f"`{u.path}`, from `{u.source}`:"
            if markdown
            else f"{u.path}, from {u.source}:",
        ]
        if u.patch is None:
            parts += [
                "",
                f"(no patch: the originally seeded version cannot be rebuilt; compare with `{u.source}` at {source})",
            ]
            continue
        text = u.patch.decode("utf-8", errors="replace").rstrip("\n")
        if markdown:
            longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
            fence = "`" * max(3, longest + 1)
            parts += ["", f"{fence}diff", text, fence]
        else:
            parts += ["", text]
    return "\n".join(parts) + "\n"


def announced_notes(items: list[Announcement], *, markdown: bool) -> str:
    """The section of a commit message or PR/MR description that shows `items`."""
    if not items:
        return ""
    parts = [
        "## Files you already had" if markdown else "Files you already had",
        "",
        (
            "skillship would have created these files, but your repository already "
            "has its own, which skillship never changes. Add what follows to each "
            "of them yourself, where it fits; it is shown again only when it changes."
        ),
    ]
    for a in items:
        text = a.text.decode("utf-8", errors="replace").strip("\n")
        parts += [
            "",
            f"`{a.path}`, from `{a.source}`:"
            if markdown
            else f"{a.path}, from {a.source}:",
            "",
        ]
        if markdown:
            longest = max((len(m) for m in re.findall(r"`+", text)), default=0)
            fence = "`" * max(3, longest + 1)
            parts += [fence, text, fence]
        else:
            parts.append(text)
    return "\n".join(parts) + "\n"


def _notes(
    seeded: list[SeededUpdate],
    announced: list[Announcement],
    source: str,
    *,
    markdown: bool,
) -> str:
    sections = [
        seeded_notes(seeded, source, markdown=markdown),
        announced_notes(announced, markdown=markdown),
    ]
    return "\n".join(s for s in sections if s)


def _commit(
    clone: Path,
    profile: Profile,
    source: str,
    changed: str,
    changes: list[str],
    seeded: list[SeededUpdate],
    announced: list[Announcement],
    *,
    sign: bool,
    ident: list[str],
) -> None:
    name, _, sha = source.rpartition("@")
    counts: dict[str, int] = {}
    for line in changed.splitlines():
        status = line[:1]
        counts[status] = counts.get(status, 0) + 1
    words = {"A": "added", "M": "changed", "D": "removed"}
    summary = (
        ", ".join(
            f"{n} {words.get(s, s)}"
            for s, n in sorted(counts.items(), key=lambda x: "AMD".find(x[0]))
        )
        or "no delivered file changed, only the record"
    )
    if changes:
        message = (
            f"{headline(changes)}\n\n{change_list(changes)}\n"
            f"Delivery of {profile.name} by skillship from {source}: {summary}.\n"
        )
    else:
        message = (
            f"chore: deliver {profile.name} from {name}@{sha[:12]}\n\n"
            f"Delivered by skillship from {source}: {summary}.\n"
        )
    notes = _notes(seeded, announced, source, markdown=False)
    if notes:
        message += "\n" + notes
    # verbatim: the default cleanup strips trailing blanks a patch line may need
    args = [*ident, "commit", "--quiet", "--cleanup=verbatim", "-F", "-"]
    if sign:
        args.insert(len(ident) + 1, "-S")
    else:
        args = ["-c", "commit.gpgsign=false", *args]
    done = gitops.run(clone, "git", *args, check=False, input=message)
    if done.returncode != 0:
        raise SkillshipError(
            f"cannot commit the delivery:\n{(done.stderr or done.stdout).strip()}"
        )


def _is_delivery(message: str, name: str) -> bool:
    """Whether a commit message is one `_commit` writes for the distro `name`."""
    if re.search(
        rf"^Delivery of {re.escape(name)} by skillship from \S+@[0-9a-f]{{40,64}}: ",
        message,
        re.MULTILINE,
    ):
        return True
    return message.startswith(f"chore: deliver {name} from ") and bool(
        re.search(
            r"^Delivered by skillship from \S+@[0-9a-f]{40,64}: ", message, re.MULTILINE
        )
    )


def _carry_over(
    clone: Path,
    name: str,
    url: str,
    record: dict[str, Any],
    head: str,
    *,
    discard: bool,
    sign: bool,
    ident: list[str],
    out: Outcome,
) -> None:
    """Replay the commits others added to the branch `head` onto the new delivery.

    Each keeps its author and message; the deliverer commits and signs it, like
    the delivery it now sits on. A commit whose change the delivery or the target
    branch already holds is dropped. Merge commits are not replayed: the delivery
    starts from the target branch as it is, so what they merged is already there.
    """
    shas = gitops.git(
        clone, "rev-list", "--reverse", "--topo-order", "refs/skillship/head",
        "^HEAD^", "^refs/skillship/base",
    ).split()  # fmt: skip
    records, entries = read_records(clone), _listed(clone, record)
    discard_hint = (
        f"or discard every commit added to `{head}` with `--overwrite-branch`."
    )
    for sha in shas:
        parents, label, message = gitops.git(
            clone, "show", "--no-patch", "--format=%P%x00%h %s (%an)%x00%B", sha
        ).split("\0", 2)
        if _is_delivery(message, name):
            continue
        if discard:
            out.say(f"  discards {label} from `{head}`")
            continue
        if " " in parents:
            if gitops.git(clone, "diff-tree", "--cc", "--no-commit-id", sha).strip():
                out.say(
                    f"  {label} merged by hand on `{head}` is not carried over; "
                    "check that the result still holds what it decided"
                )
            continue
        signing = ["-S"] if sign else []
        config = [] if sign else ["-c", "commit.gpgsign=false"]
        done = gitops.run(
            clone, "git", *config, *ident, "cherry-pick", *signing, sha, check=False
        )
        if done.returncode == 0:
            out.say(f"  carries over {label} from `{head}`")
            continue
        conflicts = gitops.git(
            clone, "-c", "core.quotePath=false", "diff", "--name-only",
            "--diff-filter=U",
        ).splitlines()  # fmt: skip
        if conflicts:
            raise SkillshipError(
                f"{url}: a commit added to `{head}` does not apply to this delivery:\n"
                f"  {label}\n"
                + "\n".join(f"    {path}" for path in conflicts)
                + "\nNothing was pushed. Merge the open request first and deliver "
                "again, bring the change into the source or the target branch, "
                + discard_hint
            )
        if gitops.git(clone, "status", "--porcelain").strip():
            raise SkillshipError(
                f"cannot carry over {label}:\n{(done.stderr or done.stdout).strip()}"
            )
        # nothing left of it: the delivery or the target branch holds the change
        gitops.git(clone, "cherry-pick", "--skip")
    changed = [f"  {d.path} ({d.change})" for d in drift(clone, record)]
    if read_records(clone) != records:
        changed.append(f"  {RECORD} (modified)")
    if changed:
        raise SkillshipError(
            f"{url}: commits added to `{head}` change files this delivery writes:\n"
            + "\n".join(changed)
            + "\nNothing was pushed. The next delivery would undo such a change, so "
            "make it in the source and deliver again, " + discard_hint
        )
    for plugin, entry in _listed(clone, record).items():
        if entry != entries.get(plugin):
            out.say(
                f"  `{head}` changes the {MARKETPLACE} entry of `{plugin}`; a delivery "
                "after the merge sets it back"
            )


def _listed(clone: Path, record: dict[str, Any]) -> dict[str, Any]:
    """The target's marketplace entries of the plugins `record` delivers."""
    path = inside(clone, MARKETPLACE)
    if not record.get("plugins") or not path.is_file():
        return {}
    try:
        plugins = json.loads(path.read_text(encoding="utf-8"))["plugins"]
        return {
            e["name"]: e
            for e in plugins
            if isinstance(e, dict) and e.get("name") in record["plugins"]
        }
    except (ValueError, KeyError, TypeError) as exc:
        raise SkillshipError(f"the target's {MARKETPLACE} is not valid: {exc}") from exc


def _gate(root: Path, clone: Path, name: str, command: str, base: str) -> None:
    """Run a gate in the source repo `root`, against the target clone.

    Never in the clone: a file the recipient planted there (a module next to a
    script, a `uv.toml`) would run with the sender's credentials.
    """
    argv = [
        arg.replace("{base}", base).replace("{target}", clone.as_posix())
        for arg in shlex.split(command)
    ]
    print(f"gate `{name}`: {shlex.join(argv)}", flush=True)
    try:
        # the gate is the source repo's code and needs no credentials
        done = subprocess.run(argv, cwd=root, env=ci.scrubbed_env(), check=False)
    except OSError as exc:
        raise SkillshipError(f"cannot run the `{name}` gate: {exc}") from exc
    if done.returncode != 0:
        raise SkillshipError(
            f"the `{name}` gate failed on the target clone (exit {done.returncode}); "
            "nothing was pushed"
        )


def _push(
    clone: Path,
    profile: Profile,
    target: dict[str, Any],
    forge: str | None,
    branch: str,
    head: str,
    seen: str,
    source: str,
    changes: list[str],
    out: Outcome,
) -> None:
    """Push to `branch`, or propose it: replace `head`, last seen at `seen`, and open a request."""
    if not head:
        gitops.git(clone, "push", "--quiet", "origin", f"HEAD:refs/heads/{branch}")
        out.say(f"{target['url']}: pushed to `{branch}`")
        return
    ref = f"refs/heads/{head}"
    # the lease refuses the push when someone added a commit since `head` was read
    done = gitops.run(
        clone, "git", "push", "--quiet", f"--force-with-lease={ref}:{seen}",
        "origin", f"HEAD:{ref}", check=False,
    )  # fmt: skip
    if done.returncode != 0:
        detail = (done.stderr or done.stdout).strip()
        now = gitops.git(clone, "ls-remote", "origin", ref, check=False).split()
        if now and now[0] != seen:
            raise SkillshipError(
                f"{target['url']}: `{head}` changed while the delivery was prepared; "
                "nothing was pushed. Deliver again to take the new commits along."
            )
        raise SkillshipError(f"cannot push `{head}`:\n{detail}")
    assert forge
    body = (
        f"Delivered by skillship from `{source}`.\n\n"
        f"Every delivery until this is merged rewrites the branch `{head}` and "
        "carries over the commits you add to it. A change to a delivered file "
        "belongs in the source instead: it stops the next delivery.\n"
    )
    if changes:
        body += f"\n## Changes\n\n{change_list(changes)}"
    notes = _notes(out.seeded, out.announced, source, markdown=True)
    if len(body) + len(notes) > _BODY_LIMIT:
        names = ", ".join(f"`{x.path}`" for x in [*out.seeded, *out.announced])
        notes = (
            f"\n## Files to update yourself\n\n{names}: what to change in them is "
            "too long for this description and is in the delivery commit's message.\n"
        )
    elif notes:
        notes = "\n" + notes
    title = headline(changes) if changes else f"chore: deliver {profile.name}"
    url = gitops.open_pull_request(clone, forge, branch, head, title, body + notes)
    kind = "pull request" if forge == "github" else "merge request"
    out.say(f"{target['url']}: pushed `{head}`, {kind} {url}")


def rmtree(path: Path) -> None:
    """Remove a directory, including the read-only files git leaves behind on Windows."""

    def force(func: Any, p: str, _exc: Any) -> None:
        Path(p).chmod(0o700)
        func(p)

    if sys.version_info >= (3, 12):
        shutil.rmtree(path, onexc=force)
    else:  # pragma: no cover
        shutil.rmtree(path, onerror=force)
