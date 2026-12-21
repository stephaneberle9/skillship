"""Build a distro from its lock: the staging trees, `.skillship.json` and the archives.

Each distinct layout of the profile's targets gets its own tree under
`<out>/<distro>/staging/<shape>/`. An `archive` target zips the tree of its
layout as `<distro>-<shape>.zip`; an `agensi` target (see `upload`) writes its
pack from the `skills` tree, under `<out>/<distro>/agensi/`.

The zip is deterministic: entries sorted, one fixed timestamp, Unix permissions
from git, and text files with LF line endings. Two builds of the same lock from
the same source commit produce the same bytes.

Besides the skills and extras the lock lists, build writes the files the lock
lists under `generated`: a `plugin.json` and a README per delivered plugin, in a
marketplace the `marketplace.json` too, in the `skills` shape a README when the
profile asks for one. Every delivered text file is rewritten as the
lock counts (see `rewrite`). Where a flattening layout puts several source
plugins' `.mcp.json` or `CONNECTORS.md` on one path, build writes the merged
file (see `connectors`).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import tempfile
import zipfile
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

import yaml

from skillship import connectors, lockfile, preflight, upload
from skillship import profile as profile_mod
from skillship.errors import NotImplementedYet, SkillshipError
from skillship.layout import Layout, check_dest
from skillship.profile import BUILD_TARGETS_IMPLEMENTED, Profile
from skillship.resolve import (
    LICENSE_FILES,
    extra_dest,
    extra_source,
    merge_mcp,
    merged_docs,
    rewrite_file,
    rewriter,
)
from skillship.source import _FRONTMATTER, SourceRepo

RECORD = ".skillship.json"
ZIP_EPOCH = (1980, 1, 1, 0, 0, 0)

# Targets `build` has nothing to do for: `deliver` handles them.
DELIVER_ONLY = ("git",)

# Keys of a source `plugin.json` a delivered plugin does not keep: the repository
# and homepage are the source's, component paths may name files that do not
# ship, and `dependencies` and `license` are set from the lock and the profile.
_DROPPED_KEYS = (
    "repository", "homepage", "commands", "agents", "skills", "hooks",
    "mcpServers", "outputStyles", "lspServers", "dependencies", "license",
)  # fmt: skip

# Fields of a source marketplace entry a delivered entry keeps: how a catalog
# names, sorts and finds the plugin. The others change what the plugin does or
# say where it comes from, and stay with the source.
_CATALOG_KEYS = ("displayName", "category", "tags", "keywords")


@dataclass
class BuildResult:
    staging: Path
    archives: list[Path]
    source: str
    dirty: bool
    preflights: list[tuple[Path, preflight.Report]] = field(default_factory=list)


@dataclass
class DeliveredFile:
    data: bytes
    mode: int
    ownership: str  # owned | merged | seeded
    source: str | None = (
        None  # the source repo file it is made from; None when generated
    )
    # a seeded target file: the source files joined into it (`source` names them
    # with ` + `), and the file to announce when the target holds its own
    parts: tuple[str, ...] = ()
    announce: str | None = None


def build(
    repo: SourceRepo,
    profile: Profile,
    lock: dict[str, Any],
    lock_digest: str,
    out: Path,
) -> BuildResult:
    for target in profile.targets:
        kind = target["type"]
        if kind not in BUILD_TARGETS_IMPLEMENTED + DELIVER_ONLY:
            raise NotImplementedYet(f"target type `{kind}` is not implemented yet")

    sha, dirty = repo.head()
    source = f"{repo.name()}@{sha}" if sha else repo.name()

    base = out / profile.name
    staging = base / "staging"
    for path in (out, base, staging, base / upload.AGENSI):
        if path.is_symlink():
            raise SkillshipError(
                f"{path} is a symlink; build writes only into a real directory"
            )
    if staging.exists():
        shutil.rmtree(staging)

    archives = []
    preflights = []
    for layout, targets in profile_mod.layouts(profile):
        view = lockfile.view(lock, layout)
        contents = delivered(repo, profile, view)
        record: dict[str, Any] = {
            "distro": profile.name,
            "source": source,
            "lock-digest": lock_digest,
            "files": {
                dest: {
                    "ownership": f.ownership,
                    "sha256": hashlib.sha256(f.data).hexdigest(),
                }
                for dest, f in sorted(contents.items())
            },
        }
        if dirty:
            record["dirty"] = True
        contents[RECORD] = DeliveredFile(
            json_text(record, sort_keys=True, ensure_ascii=True).encode(), 0o644, ""
        )

        tree = staging / profile.slugs.get(layout, layout.shape)
        for dest, f in contents.items():
            path = tree / dest
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(f.data)

        files = {d: (f.data, f.mode) for d, f in contents.items()}
        for target in targets:
            kind = target["type"]
            if kind == "archive":
                archive = base / f"{profile_mod.archive_name(profile, target)}.zip"
                _zip(archive, files)
                archives.append(archive)
            elif kind == upload.AGENSI:
                name = target.get("name", profile.name)
                title = target.get("title", profile.name)
                package = upload.agensi_archive(repo, layout, view, files, title)
                archive = base / kind / f"{name}.zip"
                _zip(archive, package)
                archives.append(archive)
                report = preflight.scan(package)
                path = base / kind / f"{name}.preflight.md"
                _atomic(path, preflight.render(report, name).encode("utf-8"))
                preflights.append((path, report))
    return BuildResult(staging, archives, source, dirty, preflights)


def delivered(
    repo: SourceRepo, profile: Profile, lock: dict[str, Any]
) -> dict[str, DeliveredFile]:
    """Delivered path -> content, for every file of the delivery but `.skillship.json`.

    `lock` is the lock as one layout sees it (`lockfile.view`).
    """
    layout = Layout.from_lock(lock)
    shipped = [entry["id"] for entry in lock.get("skills", [])]
    rw = rewriter(repo, layout, shipped, profile.provided)
    out: dict[str, DeliveredFile] = {}
    listed: dict[str | None, list[tuple[str, str]]] = {}  # plugin -> (skill, SKILL.md)

    def put(
        dest: str,
        data: bytes,
        mode: int,
        ownership: str = "owned",
        source: str | None = None,
    ) -> None:
        check_dest(dest)
        if dest in out or dest == RECORD:
            raise SkillshipError(f"two files of the lock land on `{dest}`")
        out[dest] = DeliveredFile(data, mode, ownership, source)

    def content(src: str, skill: str | None, merged: list[str] | None = None) -> bytes:
        out = rewrite_file(rw, repo, src, skill, merged)
        if out is None:  # binary, or text in another encoding: not rewritten
            return normalized((repo.root / src).read_bytes())
        return out.text.encode("utf-8")

    for entry in lock.get("skills", []):
        skill = repo.skills.get(entry["id"])
        if skill is None:
            raise SkillshipError(
                f"the lock ships `{entry['id']}`, which is no skill of the source repo"
            )
        home = skill.plugin or repo.home_plugin_name()
        for rel in entry["files"]:
            src = f"{repo.rel(skill.path)}/{rel}"
            if ".." in PurePosixPath(rel).parts or repo.is_symlink(src):
                raise SkillshipError(
                    f"the lock ships `{src}`, which is not a plain file of the skill"
                )
            if not (repo.root / src).is_file():
                raise SkillshipError(f"the lock ships `{src}`, which does not exist")
            dest = layout.skill_file(home, skill.name, rel)
            sid = entry["id"] if rel == "SKILL.md" else None
            put(dest, content(src, sid), repo.mode(src), source=src)
        if not skill.is_shared:
            listed.setdefault(layout.plugin_name(home), []).append(
                (skill.name, layout.skill_file(home, skill.name, "SKILL.md"))
            )

    mcp: dict[str, list[str]] = {}
    extras = lock.get("extras", [])
    for extra in extras:
        _check_extra(repo, extra)
    docs = merged_docs(repo, layout, extras)
    in_docs = {path for paths in docs.values() for path in paths}
    for extra in extras:
        dest = extra_dest(repo, layout, extra)
        if dest.endswith(".mcp.json"):
            mcp.setdefault(dest, []).append(extra)
        elif extra in in_docs:
            continue
        elif (
            dest not in out
        ):  # two plugins' identical copies; `lock` refuses differing ones
            put(dest, content(extra, None), repo.mode(extra), source=extra)
    for dest, paths in mcp.items():
        merged = merge_mcp([(repo.root / p).read_bytes() for p in paths], paths)
        put(dest, json_bytes(merged), 0o644)
    for dest, paths in docs.items():
        texts = [content(p, None, paths).decode("utf-8") for p in paths]
        put(dest, connectors.merge(texts).encode("utf-8"), 0o644)

    plugins = {p["name"]: p for p in lock.get("plugins", [])}
    expected = layout.generated(list(plugins), readme=True)
    for dest in lock.get("generated", []):
        if dest not in expected:
            raise SkillshipError(
                f"the lock generates `{dest}`, which skillship does not write"
            )
        kind, plugin = expected[dest]
        if kind == "marketplace":
            market = _marketplace(repo, layout, lock, plugins)
            put(dest, json_bytes(market), 0o644, "merged")
        elif kind == "manifest":
            assert plugin
            manifest = _manifest(repo, profile, layout, plugins[plugin])
            put(dest, json_bytes(manifest), 0o644)
        else:
            entry = plugins.get(plugin) if plugin else None
            readme = _readme(
                repo, layout, plugin, entry, sorted(listed.get(plugin, [])), out
            )
            put(dest, readme.encode("utf-8"), 0o644)
    return out


def _check_extra(repo: SourceRepo, extra: str) -> None:
    _, rel = extra_source(repo, extra)
    ok = (
        extra in LICENSE_FILES
        or rel in (".mcp.json", "CONNECTORS.md")
        or (rel.startswith("connectors/") and ".." not in PurePosixPath(rel).parts)
    )
    path = repo.root / extra
    if (
        not ok
        or repo.is_symlink(extra)
        or not path.is_file()
        or not path.resolve().is_relative_to(repo.root.resolve())
    ):
        raise SkillshipError(
            f"the lock ships `{extra}`, which is no license file or MCP extra of the source repo"
        )


def _sources(repo: SourceRepo, entry: dict[str, Any]) -> list[dict[str, Any]]:
    """The `plugin.json` of each source plugin a delivered plugin is made of."""
    names = entry.get("from", [entry["name"]])
    return [repo.manifest(n if n in repo.plugin_names() else None) for n in names]


def _manifest(
    repo: SourceRepo, profile: Profile, layout: Layout, entry: dict[str, Any]
) -> dict[str, Any]:
    manifests = _sources(repo, entry)
    if not layout.merged:
        out = {k: v for k, v in manifests[0].items() if k not in _DROPPED_KEYS}
        out["name"] = entry["name"]
    else:
        out = {"name": entry["name"]}
        if entry.get("description"):
            out["description"] = entry["description"]
        authors = [m.get("author") for m in manifests]
        if authors and authors[0] and all(a == authors[0] for a in authors):
            out["author"] = authors[0]
    licenses = [m.get("license") for m in manifests]
    if (
        profile.license == "inherit"
        and licenses
        and licenses[0]
        and all(lic == licenses[0] for lic in licenses)
    ):
        out["license"] = licenses[0]
    if entry.get("dependencies"):
        out["dependencies"] = entry["dependencies"]
    return out


def _description(repo: SourceRepo, layout: Layout, entry: dict[str, Any]) -> str | None:
    if layout.merged:
        return entry.get("description")
    value = _sources(repo, entry)[0].get("description")
    return value if isinstance(value, str) else None


def _catalog_fields(
    repo: SourceRepo, layout: Layout, entry: dict[str, Any]
) -> dict[str, Any]:
    """The catalog fields the source marketplace lists for a delivered plugin.

    A merged plugin has a name of its own, and gets the other fields only when
    every source plugin it is made of has the same value.
    """
    plugins = repo.marketplace().get("plugins")
    listed = {
        p.get("name"): p
        for p in (plugins if isinstance(plugins, list) else [])
        if isinstance(p, dict)
    }
    entries = [listed.get(n, {}) for n in entry.get("from", [entry["name"]])]
    return {
        key: entries[0][key]
        for key in _CATALOG_KEYS
        if key in entries[0]
        and all(e.get(key) == entries[0][key] for e in entries)
        and not (layout.merged and key == "displayName")
    }


def _marketplace(
    repo: SourceRepo,
    layout: Layout,
    lock: dict[str, Any],
    plugins: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    entries = []
    for name in sorted(plugins):
        item: dict[str, Any] = {"name": name}
        description = _description(repo, layout, plugins[name])
        if description:
            item["description"] = description
        item.update(_catalog_fields(repo, layout, plugins[name]))
        item["source"] = f"./plugins/{name}"
        entries.append(item)
    owner = repo.marketplace().get("owner") or {"name": repo.name()}
    name = lock["layout"]["marketplace"]
    out = {"name": name, "owner": owner, "plugins": entries}
    allowed = other_marketplaces(plugins.values(), name)
    if allowed:
        out[ALLOW] = allowed
    return out


# Claude Code installs a dependency from another marketplace only when the
# marketplace of the depending plugin lists that marketplace here.
ALLOW = "allowCrossMarketplaceDependenciesOn"


def other_marketplaces(plugins: Any, own: str) -> list[str]:
    """The marketplaces, besides `own`, that the delivered plugins' dependencies name."""
    found = set()
    for entry in plugins:
        for dep in entry.get("dependencies") or []:
            if isinstance(dep, dict):
                where = dep.get("marketplace")
            else:
                where = str(dep).partition("@")[2]
            if where and where != own:
                found.add(str(where))
    return sorted(found)


def _readme(
    repo: SourceRepo,
    layout: Layout,
    plugin: str | None,
    entry: dict[str, Any] | None,
    skills: list[tuple[str, str]],
    out: dict[str, DeliveredFile],
) -> str:
    """A README listing the delivered skills, linked to their SKILL.md."""
    base = layout.plugin_dir(plugin) if plugin else layout.root
    lines = [f"# {plugin or 'Skills'}", ""]
    description = _description(repo, layout, entry) if entry else None
    if description:
        lines += [description, ""]
    rows: dict[bool, list[str]] = {True: [], False: []}
    for name, skill_md in skills:
        meta = _frontmatter(out[skill_md].data)
        invocable = meta.get("user-invocable", True) is not False
        link = PurePosixPath(skill_md).relative_to(base).as_posix()
        label = f"/{name}" if invocable else name
        text = " ".join(str(meta.get("description", "")).split()).replace("|", "\\|")
        rows[invocable].append(f"| [`{label}`]({link}) | {text} |")
    header = ["| Skill | Description |", "| --- | --- |"]
    if rows[True]:
        lines += ["## Skills", "", *header, *rows[True], ""]
    if rows[False]:
        lines += [
            "## Background Skills",
            "",
            "Other skills load these; invoking them as slash commands has no effect.",
            "",
            *header,
            *rows[False],
            "",
        ]
    deps = (entry or {}).get("dependencies") or []
    if rows[True] or rows[False]:
        lines += _other_agents(
            dependencies=bool(deps),
            mcp=(base / ".mcp.json").as_posix() in out,
            background=bool(rows[False]),
        )
    if deps:
        lines += [
            "## Dependencies",
            "",
            "Installed automatically with this plugin:",
            "",
        ]
        for dep in deps:
            if isinstance(dep, str) and "@" not in dep:
                lines.append(f"- [`{dep}`](../{dep}/README.md)")
            else:
                name = dep.get("name") if isinstance(dep, dict) else dep
                lines.append(f"- `{name}`")
        lines.append("")
    return "\n".join(lines)


def _other_agents(dependencies: bool, mcp: bool, background: bool) -> list[str]:
    """How an agent other than Claude takes the skills, and what differs there.

    skillship does not know how the recipient installs the delivery in Claude
    (an upload, a marketplace, a copy), so the README gives no Claude steps.
    The copy route holds for every shape, because each keeps its skills in one
    `skills/` directory beside the README.
    """
    intro = (
        "The skills follow the open [Agent Skills](https://agentskills.io) format, so "
        "agents other than Claude can use them too. Copy the folders under "
        "[`skills/`](skills/) into the skills directory your agent reads: "
        "`~/.agents/skills/` is read by Codex, Cursor, Gemini CLI, GitHub Copilot and "
        "OpenCode. To update, copy them again."
    )
    names = (
        "- **Skill names** carry no plugin prefix. Invoke a skill by its bare name, in "
        "your agent's own syntax."
    )
    lines = ["## Other agents", "", intro, "", names]
    if dependencies:
        lines.append(
            "- **Dependencies** are not installed for you: copy the skills of the "
            "plugins under [Dependencies](#dependencies) as well."
        )
    if background:
        lines.append("- **Background skills** may be listed like any other skill.")
    if mcp:
        lines.append(
            "- **MCP servers** from [`.mcp.json`](.mcp.json) have to be added to your "
            "agent's own MCP configuration."
        )
    return [*lines, ""]


def _frontmatter(data: bytes) -> dict[str, Any]:
    m = _FRONTMATTER.match(data.decode("utf-8", errors="replace"))
    if not m:
        return {}
    try:
        meta = yaml.safe_load(m.group(1))
    except yaml.YAMLError:
        return {}
    return meta if isinstance(meta, dict) else {}


def normalized(data: bytes) -> bytes:
    """Text with LF line endings; binary (anything with a NUL byte) unchanged."""
    if b"\0" in data[:8192]:
        return data
    return data.replace(b"\r\n", b"\n")


_WIDTH = 80  # prettier's default print width


def json_text(data: Any, *, sort_keys: bool = False, ensure_ascii: bool = False) -> str:
    """`data` as JSON the way prettier prints it, so a recipient's formatter leaves it alone.

    An object takes one line per key. An array stays on one line while it fits
    the print width, and takes one line per element otherwise, or when it holds
    an object, or two or more arrays of two or more elements each.
    """

    def scalar(v: Any) -> str:
        return json.dumps(v, ensure_ascii=ensure_ascii)

    def inline(v: Any) -> str | None:
        """`v` on one line; None when it breaks whatever the width."""
        if isinstance(v, dict):
            return None if v else "{}"
        if isinstance(v, (list, tuple)):
            if len(v) > 1 and all(
                isinstance(e, (list, tuple)) and len(e) > 1 for e in v
            ):
                return None
            parts = [inline(e) for e in v]
            if any(p is None for p in parts):
                return None
            return "[" + ", ".join(p for p in parts if p is not None) + "]"
        return scalar(v)

    def render(v: Any, indent: int, used: int, comma: int) -> str:
        """`v`, starting `used` columns into a line indented by `indent`, a comma after it or not."""
        one = inline(v)
        fits = (
            not isinstance(v, (list, tuple)) or used + len(one or "") + comma <= _WIDTH
        )
        if one is not None and fits:
            return one
        pad = " " * (indent + 2)
        lines = []
        if isinstance(v, dict):
            items = sorted(v.items()) if sort_keys else list(v.items())
            for i, (k, value) in enumerate(items):
                key = scalar(str(k)) + ": "
                last = i == len(items) - 1
                lines.append(
                    pad + key + render(value, indent + 2, len(pad) + len(key), not last)
                )
            brackets = "{}"
        else:
            for i, e in enumerate(v):
                lines.append(pad + render(e, indent + 2, len(pad), i < len(v) - 1))
            brackets = "[]"
        return f"{brackets[0]}\n" + ",\n".join(lines) + f"\n{' ' * indent}{brackets[1]}"

    return render(data, 0, 0, 0) + "\n"


def json_bytes(data: Any) -> bytes:
    return json_text(data).encode("utf-8")


def canonical_json(data: Any) -> bytes:
    """The form a record's hash of a JSON file is taken over; it never changes with the layout."""
    return (json.dumps(data, indent=2, ensure_ascii=False) + "\n").encode("utf-8")


def _zip(path: Path, contents: dict[str, tuple[bytes, int]]) -> None:
    _atomic(path, contents)


def _atomic(path: Path, data: bytes | dict[str, tuple[bytes, int]]) -> None:
    """Write `data`, or a zip of it, to `path` without following a symlink there.

    Written to a fresh file and moved into place: `os.replace` swaps the
    directory entry, so a symlink planted at `path` is replaced, never followed.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.parent.is_symlink():
        raise SkillshipError(
            f"{path.parent} is a symlink; build writes only into a real directory"
        )
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".", suffix=".part")
    try:
        with os.fdopen(fd, "wb") as fh:
            if isinstance(data, bytes):
                fh.write(data)
            else:
                _write_zip(fh, data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def _write_zip(fh: Any, contents: dict[str, tuple[bytes, int]]) -> None:
    with zipfile.ZipFile(fh, "w", zipfile.ZIP_DEFLATED) as zf:
        for name in sorted(contents):
            data, mode = contents[name]
            info = zipfile.ZipInfo(name, ZIP_EPOCH)
            info.create_system = 3  # Unix, so the permission bits are honored
            info.external_attr = (0o100000 | mode) << 16
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, data)
