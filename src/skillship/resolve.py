"""Resolve a profile against a source repo: which skills and files ship, and why.

The closure follows `metadata.requires` only. `metadata.suggests` is reported,
never followed. A delivered Markdown file that names a skill which does not
ship is a dangling mention; it blocks the lock unless the skill is suggested
by a shipped skill, the mention is phrased conditionally ("when installed"),
or the profile acknowledges it.

Which skills and files ship is the same for every target. What a target makes
of them depends on its layout, so everything below is resolved once per
distinct layout of the profile's targets, as a `Variant`.

A plugin the profile lists under `provided` reaches the recipient from another
marketplace. Its skills never ship from this distro: the closure stops at them,
a mention of one is no dangling mention, and a delivered plugin whose skills
require one depends on `<plugin>@<marketplace>` instead.

The delivered text is rewritten (see `rewrite`). In a flattening layout, the
`skills` and `plugin` shapes and a flattened marketplace, that includes
flattening, and a mention of a source plugin flattening cannot rewrite blocks
the lock unless the profile acknowledges that plugin. Such a layout also puts
the source plugins' MCP extras on one path: their `.mcp.json` and
`CONNECTORS.md` files are merged, and any other two differing files there block
the lock.
"""

from __future__ import annotations

import json
import re
from collections import defaultdict, deque
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from skillship import config, connectors, upload
from skillship import profile as profile_mod
from skillship.errors import SkillshipError
from skillship.layout import Layout
from skillship.profile import Profile
from skillship.rewrite import Rewrite, Rewriter, Rewritten
from skillship.source import SourceRepo

LICENSE_FILES = ("LICENSE", "LICENSE.md", "LICENSE.txt")

# Wells whose files describe the recipient's repo, not this one; mentions there are examples.
EXEMPLAR_WELLS = ("templates", "examples")

# How a document relies on a skill by name: `/skill`, `plugin:skill`, or
# "the `skill` skill". A bare backticked name is an illustration. The same
# rule as the plugin checks' DEPEND verdict, so both agree on what a mention is.
_MENTION = re.compile(r"`(/)?(?:([a-z0-9-]+):)?([a-z0-9-]+)`")
_CONDITIONAL = re.compile(
    r"\b(?:(?:when|if)\s+installed|(?:wenn|falls|sofern)\s+installiert)\b",
    re.IGNORECASE,
)
_PARAGRAPH = re.compile(r"(?:[^\n]*\S[^\n]*(?:\n|$))+")


@dataclass
class Dangling:
    ref: str
    at: str
    status: str  # acknowledged | suggested | conditional | blocking


@dataclass
class DeadLink:
    at: str
    target: str
    fix: str  # the profile edit or source change that makes it resolve


@dataclass
class Unflattened:
    plugin: str
    at: str
    status: str  # acknowledged | blocking


@dataclass
class PluginEntry:
    """A delivered plugin of a marketplace."""

    name: str
    sources: list[str]  # the source plugins it is made of
    dependencies: list[Any]  # `plugin.json` entries
    description: str | None = None  # a merged plugin's; else the source's


@dataclass
class Variant:
    """What one layout makes of the shipped skills and files."""

    layout: Layout
    targets: list[str] = field(default_factory=list)  # the targets that use it
    plugins: list[PluginEntry] = field(default_factory=list)
    generated: list[str] = field(
        default_factory=list
    )  # delivered paths skillship writes itself
    rewritten: dict[str, int] = field(
        default_factory=dict
    )  # repo path -> number of rewrites
    rewrites: dict[str, list[Rewrite]] = field(default_factory=dict)
    unflattened: list[Unflattened] = field(default_factory=list)
    dead_links: list[DeadLink] = field(default_factory=list)
    uploads: upload.Uploads = field(default_factory=upload.Uploads)
    errors: list[str] = field(default_factory=list)

    @property
    def blocking_unflattened(self) -> list[Unflattened]:
        return [u for u in self.unflattened if u.status == "blocking"]


@dataclass
class Resolution:
    skills: dict[str, str] = field(
        default_factory=dict
    )  # id -> reason, in resolution order
    parent: dict[str, str] = field(
        default_factory=dict
    )  # id -> the skill that required it
    files: dict[str, list[str]] = field(default_factory=dict)
    extras: list[str] = field(
        default_factory=list
    )  # non-skill files that ship, repo-relative: LICENSE, MCP extras
    suggested: dict[str, list[str]] = field(
        default_factory=dict
    )  # ref -> shipped skills suggesting it
    dangling: list[Dangling] = field(default_factory=list)
    provided: dict[str, list[str]] = field(
        default_factory=dict
    )  # skill of a provided plugin -> shipped skills requiring it
    provided_used: set[str] = field(
        default_factory=set
    )  # provided plugins something that ships relies on
    provided_by: dict[str, list[str]] = field(
        default_factory=dict
    )  # marketplace `provided` names -> the distros of this repo delivering it
    target_files: list[config.TargetFileSet] = field(default_factory=list)
    variants: list[Variant] = field(default_factory=list)  # one per distinct layout
    errors: list[str] = field(default_factory=list)

    @property
    def blocking(self) -> list[Dangling]:
        return [d for d in self.dangling if d.status == "blocking"]


def resolve(repo: SourceRepo, profile: Profile, cross_check: bool = True) -> Resolution:
    res = Resolution()
    queue: deque[str] = deque()
    # `exclude` takes skills out of what `include` matches; what a shipped skill
    # requires cannot be taken out, and fails below
    excluded: set[str] = set()
    for pattern in profile.exclude:
        ids = repo.match(pattern)
        if not ids:
            res.errors.append(f"`exclude: {pattern}` matches no skill")
        excluded |= set(ids)
    for plugin in sorted(set(profile.provided) - set(repo.plugin_names())):
        res.errors.append(f"`provided: {plugin}` is no plugin of the source repo")
    elsewhere = {sid for sid, s in repo.skills.items() if s.plugin in profile.provided}
    for pattern in profile.include:
        matched = repo.match(pattern)
        ids = [sid for sid in matched if sid not in excluded | elsewhere]
        if not matched:
            res.errors.append(f"`include: {pattern}` matches no skill")
        elif not [sid for sid in matched if sid not in excluded]:
            res.errors.append(
                f"`include: {pattern}` matches only skills that `exclude` takes out"
            )
        elif not ids:
            res.errors.append(
                f"`include: {pattern}` matches only skills of plugins that "
                "`provided` leaves to another marketplace"
            )
        for sid in ids:
            if sid not in res.skills:
                res.skills[sid] = f"include {pattern}"
                queue.append(sid)
    while queue:
        sid = queue.popleft()
        for dep in repo.skills[sid].requires:
            if dep in elsewhere:
                res.provided.setdefault(dep, []).append(sid)
                res.provided_used.add(repo.skills[dep].plugin or "")
            elif dep not in res.skills:
                res.skills[dep] = f"required by {sid}"
                res.parent[dep] = sid
                queue.append(dep)

    for sid in sorted(excluded & set(res.skills)):
        res.errors.append(
            f"`{sid}` is excluded, but a shipped skill requires it: {_chain(res, sid)}"
        )

    for sid in res.skills:
        res.files[sid] = repo.files(repo.skills[sid], profile.file_excludes)
    if profile.license == "inherit":
        res.extras = [
            f
            for f in LICENSE_FILES
            if (repo.root / f).is_file() and not repo.is_symlink(f)
        ]
    sources = sorted({repo.skills[sid].plugin or "" for sid in res.skills})
    if profile.extras.get("mcp"):
        for plugin in sources:
            res.extras += repo.extras(plugin or None)
    res.target_files = config.target_file_sets(repo, profile)

    for sid in res.skills:
        for ref in repo.skills[sid].suggests:
            if ref in elsewhere:
                res.provided_used.add(repo.skills[ref].plugin or "")
            elif ref not in res.skills:
                res.suggested.setdefault(ref, []).append(sid)

    for layout, targets in profile_mod.layouts(profile):
        res.variants.append(_variant(repo, profile, layout, targets, sources, res))
    res.dangling = _dangling(repo, profile, res)
    acknowledged = {d.ref for d in res.dangling if d.status == "acknowledged"}
    acknowledged_plugins = {
        u.plugin
        for v in res.variants
        for u in v.unflattened
        if u.status == "acknowledged"
    }
    for pattern in profile.acknowledge:
        if pattern in repo.plugin_names():
            if pattern not in acknowledged_plugins:
                res.errors.append(
                    f"`acknowledge: {pattern}` matches no unflattened mention -- remove it"
                )
        elif not set(repo.match(pattern)) & acknowledged:
            res.errors.append(
                f"`acknowledge: {pattern}` matches no dangling mention -- remove it"
            )
    for plugin in sorted(set(profile.provided) & set(repo.plugin_names())):
        if plugin not in res.provided_used:
            res.errors.append(
                f"`provided: {plugin}`: nothing that ships requires, names or "
                "depends on that plugin -- remove it"
            )
    if cross_check and not res.errors:
        _check_provided(repo, profile, res)
    return res


def _check_provided(repo: SourceRepo, profile: Profile, res: Resolution) -> None:
    """Hold `provided` against the distros of this repo that deliver the named marketplaces.

    A distro that delivers a marketplace of that name must deliver each provided
    plugin there, with every skill of it that a skill shipped here requires.
    A marketplace no distro of this repo delivers cannot be checked.
    """
    markets = set(profile.provided.values())
    # marketplace -> (distro, delivered plugins, shipped skills) per delivering distro
    found: dict[str, list[tuple[str, set[str], set[str]]]] = defaultdict(list)
    for name in profile_mod.distro_names(repo.root):
        if name == profile.name:
            continue
        try:
            other = profile_mod.load(repo.root, name)
        except SkillshipError:
            continue  # reported when that distro is locked
        delivers = {
            t["layout"].marketplace for t in other.targets if t["layout"].is_marketplace
        }
        if not delivers & markets:
            continue
        theirs = resolve(repo, other, cross_check=False)
        for var in theirs.variants:
            if var.layout.is_marketplace and var.layout.marketplace in markets:
                found[str(var.layout.marketplace)].append(
                    (name, {p.name for p in var.plugins}, set(theirs.skills))
                )
    for plugin, market in sorted(profile.provided.items()):
        distros = found.get(market, [])
        res.provided_by[market] = sorted({name for name, _, _ in distros})
        if not distros:
            continue
        names = ", ".join(f"`{n}`" for n in res.provided_by[market])
        having = [skills for _, plugins, skills in distros if plugin in plugins]
        if not having:
            res.errors.append(
                f"`provided: {plugin}`: distro {names} delivers marketplace "
                f"`{market}` without a plugin `{plugin}`"
            )
            continue
        for ref, by in sorted(res.provided.items()):
            if ref.startswith(f"{plugin}:") and not any(ref in s for s in having):
                res.errors.append(
                    f"`{ref}` is required by {', '.join(f'`{s}`' for s in sorted(by))}, "
                    f"but distro {names} does not ship it to marketplace `{market}`"
                )


def _variant(
    repo: SourceRepo,
    profile: Profile,
    layout: Layout,
    targets: list[dict[str, Any]],
    sources: list[str],
    res: Resolution,
) -> Variant:
    """What `layout` makes of the skills and extras `res` ships."""
    var = Variant(layout, [profile_mod.target_label(profile, t) for t in targets])
    if layout.flattens:
        by_name: dict[str, list[str]] = defaultdict(list)
        for sid in res.skills:
            by_name[repo.skills[sid].name].append(sid)
        for name, ids in sorted(by_name.items()):
            if len(ids) > 1:
                where = layout.skill_file(None, name, "").rstrip("/") + "/"
                var.errors.append(
                    f"{layout.label} puts {', '.join(f'`{i}`' for i in sorted(ids))} "
                    f"into the same directory `{where}`"
                )
    _check_extras(repo, layout, res.extras, var.errors)
    if layout.is_marketplace and "" in sources and not repo.home_plugin_name():
        var.errors.append(
            "shape `marketplace` needs every shipped skill in a plugin, but the "
            "root skills have no `.claude-plugin/plugin.json` naming one"
        )
    if layout.has_plugins:
        var.plugins = _plugins(repo, profile, layout, sources, res)
    var.generated = list(
        layout.generated(
            [p.name for p in var.plugins], profile_mod.readme(profile, layout)
        )
    )
    texts = _rewrite(repo, profile, layout, res, var)
    agensi = any(t["type"] == upload.AGENSI for t in targets)
    if agensi or layout.shape == "plugin":
        var.uploads = upload.analyze(repo, layout, agensi, res.files, res.extras, texts)
        var.errors += var.uploads.errors
    var.dead_links = _dead_links(repo, layout, res, var, profile.provided)
    return var


def default_description(repo: SourceRepo, res: Resolution) -> str:
    """The description of a merged plugin whose profile states none: the included skills."""
    shipped = [s for s in res.skills if not repo.skills[s].is_shared]
    included = sorted(
        repo.skills[s].name for s in shipped if res.skills[s].startswith("include ")
    )
    # plain names: the upload dialog and the plugin page of Claude Desktop and
    # claude.ai print a description as text, backticks included
    names = " and ".join(
        [", ".join(included[:-1]), included[-1]] if len(included) > 1 else included
    )
    noun = "skills" if len(included) > 1 else "skill"
    them = "they require" if len(included) > 1 else "it requires"
    tail = f", with the skills {them}" if len(shipped) > len(included) else ""
    return f"The {noun} {names}{tail}."


def closure(repo: SourceRepo, start: str) -> list[str]:
    """`start` and everything it requires, transitively, in resolution order."""
    seen, queue = [start], deque([start])
    while queue:
        for dep in repo.skills[queue.popleft()].requires:
            if dep not in seen:
                seen.append(dep)
                queue.append(dep)
    return seen


def _chain(res: Resolution, sid: str) -> str:
    links = [sid]
    while links[-1] in res.parent:
        links.append(res.parent[links[-1]])
    return " <- ".join(f"`{s}`" for s in links) + f" ({res.skills[links[-1]]})"


# -- extras and plugins ------------------------------------------------------


def extra_source(repo: SourceRepo, path: str) -> tuple[str | None, str]:
    """The source plugin (None for the root) an extra belongs to, and its path inside it."""
    parts = path.split("/")
    if len(parts) > 2 and parts[0] == "plugins" and parts[1] in repo.plugin_names():
        return parts[1], "/".join(parts[2:])
    return None, path


def extra_dest(repo: SourceRepo, layout: Layout, path: str) -> str:
    """Where an extra lands in the delivery."""
    if path in LICENSE_FILES:
        return layout.root_file(path)
    plugin, rel = extra_source(repo, path)
    return layout.plugin_file(plugin or repo.home_plugin_name(), rel)


def _check_extras(
    repo: SourceRepo, layout: Layout, extras: list[str], errors: list[str]
) -> None:
    """Refuse two extras on one path, unless they agree or are `.mcp.json` files that merge."""
    by_dest: dict[str, list[str]] = defaultdict(list)
    for path in extras:
        try:
            by_dest[extra_dest(repo, layout, path)].append(path)
        except SkillshipError as exc:
            errors.append(str(exc))
            return
    for dest, paths in sorted(by_dest.items()):
        if len(paths) < 2:
            continue
        if dest.endswith(".mcp.json"):
            try:
                merge_mcp(
                    [(repo.root / p).read_bytes() for p in paths],
                    paths,
                    layout.unflattened_hint,
                )
            except SkillshipError as exc:
                errors.append(str(exc))
            continue
        if PurePosixPath(dest).name == connectors.FILE:
            continue  # merged into one file, see `connectors`
        contents = {(repo.root / p).read_bytes().replace(b"\r\n", b"\n") for p in paths}
        if len(contents) > 1:
            errors.append(
                f"{layout.label} puts {', '.join(f'`{p}`' for p in paths)} on the "
                f"same path `{dest}` -- {layout.unflattened_hint}, "
                "or `plugin-extras.mcp: false`"
            )


def merge_order(repo: SourceRepo, paths: list[str]) -> list[str]:
    """Files of several source plugins in the order they are merged: a plugin after those it depends on.

    The text of a plugin builds on that of the plugins it depends on, so theirs
    comes first. Plugins that do not depend on each other keep their name order.
    """
    by_plugin = {extra_source(repo, p)[0] or "": p for p in sorted(paths)}

    def deps(plugin: str) -> set[str]:
        found = repo.manifest(plugin or None).get("dependencies", [])
        names = set()
        for dep in found if isinstance(found, list) else []:
            name = dep.get("name", "") if isinstance(dep, dict) else str(dep)
            names.add(str(name).partition("@")[0])
        return names & set(by_plugin)

    out: list[str] = []
    left = sorted(by_plugin)
    while left:
        ready = [p for p in left if not (deps(p) & set(left)) - {p}]
        nxt = ready[0] if ready else left[0]  # a cycle: fall back to name order
        left.remove(nxt)
        out.append(by_plugin[nxt])
    return out


def merge_mcp(
    contents: list[bytes], paths: list[str], hint: str = "use shape `marketplace`"
) -> dict[str, Any]:
    """`.mcp.json` files merged: their servers side by side; one name with two configs fails."""
    servers: dict[str, Any] = {}
    owner: dict[str, str] = {}
    for data, path in zip(contents, paths):
        try:
            doc = json.loads(data)
        except ValueError as exc:
            raise SkillshipError(f"{path} is not valid JSON: {exc}") from exc
        if not isinstance(doc, dict) or not isinstance(doc.get("mcpServers", {}), dict):
            raise SkillshipError(f"{path} has no `mcpServers` object")
        for name, server in doc.get("mcpServers", {}).items():
            if name in servers and servers[name] != server:
                raise SkillshipError(
                    f"`{owner[name]}` and `{path}` configure MCP server `{name}` "
                    f"differently -- {hint}, or `plugin-extras.mcp: false`"
                )
            servers[name], owner[name] = server, path
    return {"mcpServers": dict(sorted(servers.items()))}


def _plugins(
    repo: SourceRepo,
    profile: Profile,
    layout: Layout,
    sources: list[str],
    res: Resolution,
) -> list[PluginEntry]:
    """The delivered plugins, with `dependencies` trimmed to the plugins that ship.

    A dependency on an unshipped plugin of this repo is replaced by the shipped
    plugins it brings along, because Claude Code installs dependencies
    transitively and a skill may rely on that. A dependency on a plugin of
    another marketplace is kept: the recipient can install it from there. A
    plugin the profile lists under `provided` is such a plugin, named
    `<plugin>@<marketplace>`; a delivered plugin depends on it when its source
    does, and also when one of its skills requires a skill of it.
    """
    market = repo.marketplace().get("name")
    root_name = repo.home_plugin_name()
    names = {p: (p or root_name or "") for p in sources}  # source -> plugin name
    local = {p: p for p in repo.plugin_names()}
    if root_name:
        local[root_name] = ""  # the root plugin, by name
    shipped = {names[p] for p in sources}
    provided = profile.provided
    # delivered plugin -> the provided plugins its shipped skills require
    required: dict[str, list[str]] = defaultdict(list)
    for ref, by in sorted(res.provided.items()):
        for sid in by:
            home = names[repo.skills[sid].plugin or ""]
            plugin = repo.skills[ref].plugin or ""
            if plugin not in required[home]:
                required[home].append(plugin)

    def elsewhere(name: str) -> str:
        res.provided_used.add(name)
        return f"{name}@{provided[name]}"

    def split(dep: Any) -> tuple[str, bool]:
        """A dependency's plugin name, and whether it is a plugin of this repo."""
        if isinstance(dep, dict):
            name, where = str(dep.get("name", "")), dep.get("marketplace")
        else:
            name, _, where = str(dep).partition("@")
        ours = name in local and (not where or where == market)
        return name, ours and name not in provided

    def deps_of(name: str) -> list[Any]:
        found = repo.manifest(local[name] or None).get("dependencies", [])
        return list(found) if isinstance(found, list) else []

    def trimmed(name: str) -> list[Any]:
        out: list[Any] = []
        seen = {name}
        stack = list(reversed(deps_of(name)))
        while stack:
            dep = stack.pop()
            dep_name, ours = split(dep)
            if not ours and dep_name in provided and dep_name in local:
                dep = elsewhere(dep_name)
            if not ours:
                if dep not in out:
                    out.append(dep)
            elif dep_name not in seen:
                seen.add(dep_name)
                if dep_name in shipped:
                    out.append(dep_name)
                else:
                    stack += reversed(deps_of(dep_name))
        for plugin in required.get(name, []):
            if elsewhere(plugin) not in out:
                out.append(elsewhere(plugin))
        return out

    plugin_names = sorted(n for n in shipped if n)
    if not layout.merged:
        return [PluginEntry(n, [n], trimmed(n)) for n in plugin_names]
    outside: list[Any] = []
    for n in plugin_names:
        for dep in trimmed(n):
            if not split(dep)[1] and dep not in outside:
                outside.append(dep)
    description = layout.description or default_description(repo, res)
    return [PluginEntry(layout.merged, plugin_names, outside, description)]


# -- rewriting --------------------------------------------------------------


def rewriter(
    repo: SourceRepo,
    layout: Layout,
    shipped: list[str],
    provided: dict[str, str] | None = None,
) -> Rewriter:
    skills_of: dict[str, set[str]] = defaultdict(set)
    for s in repo.skills.values():
        if s.plugin:  # shared-material too: `requires` can name it
            skills_of[s.plugin].add(s.name)
    elsewhere = {sid for sid, s in repo.skills.items() if s.plugin in (provided or {})}
    return Rewriter(
        dict(skills_of), set(shipped), layout.flattens, layout.merged, elsewhere
    )


def rewrite_file(
    rw: Rewriter,
    repo: SourceRepo,
    path: str,
    skill: str | None,
    merged: list[str] | None = None,
) -> Rewritten | None:
    """The delivered copy of a text file; None for a binary one.

    `merged` lists the files `path` is merged with. A link among them is
    pointed at the merged file first, so that its path, which names a source
    plugin, is not taken for a mention of that plugin.
    """
    text = read_text(repo, path)
    if text is None:
        return None
    if merged:
        text = connectors.retarget(text, path, merged)
    plugin = repo.skills[skill].plugin if skill else None
    is_doc = PurePosixPath(path).name == connectors.FILE
    return rw.rewrite(text, skill, plugin=plugin, connectors=is_doc)


def merged_docs(
    repo: SourceRepo, layout: Layout, extras: list[str]
) -> dict[str, list[str]]:
    """Delivered path -> the `CONNECTORS.md` files merged into it, in merge order; merges only."""
    by_dest: dict[str, list[str]] = defaultdict(list)
    for path in extras:
        if PurePosixPath(path).name != connectors.FILE:
            continue
        try:
            by_dest[extra_dest(repo, layout, path)].append(path)
        except SkillshipError:
            pass  # reported by `_check_extras`
    return {
        dest: merge_order(repo, paths)
        for dest, paths in by_dest.items()
        if len(paths) > 1
    }


def _rewrite(
    repo: SourceRepo, profile: Profile, layout: Layout, res: Resolution, var: Variant
) -> dict[str, str]:
    """Count the rewrites; returns the delivered SKILL.md text of each skill."""
    rw = rewriter(repo, layout, list(res.skills), profile.provided)
    texts: dict[str, str] = {}
    acknowledged = {p for p in profile.acknowledge if p in repo.plugin_names()}
    group = {
        path: paths
        for paths in merged_docs(repo, layout, res.extras).values()
        for path in paths
    }
    for path, label, skill in delivered_texts(repo, res.files, res.extras):
        out = rewrite_file(rw, repo, path, skill, group.get(path))
        if out is None:
            continue
        if skill:
            texts[skill] = out.text
        if out.count:
            var.rewritten[path] = out.count
            var.rewrites[path] = out.rewrites
        for plugin, line in out.unflattened:
            status = "acknowledged" if plugin in acknowledged else "blocking"
            var.unflattened.append(Unflattened(plugin, f"{label}:{line}", status))
    return texts


def delivered_texts(
    repo: SourceRepo, files: dict[str, list[str]], extras: list[str]
) -> Iterator[tuple[str, str, str | None]]:
    """(repo path, label for reports, the skill of a SKILL.md) of every file to rewrite."""
    for sid, rels in files.items():
        base = repo.rel(repo.skills[sid].path)
        for rel in rels:
            yield f"{base}/{rel}", f"{sid}/{rel}", sid if rel == "SKILL.md" else None
    for path in extras:
        if path not in LICENSE_FILES and not path.endswith(".mcp.json"):
            yield path, path, None


def read_text(repo: SourceRepo, path: str) -> str | None:
    """A file's text with LF line endings; None for a binary file."""
    data = (repo.root / path).read_bytes()
    if b"\0" in data[:8192]:
        return None
    try:
        return data.decode("utf-8").replace("\r\n", "\n")
    except UnicodeDecodeError:
        return None


# -- dead links --------------------------------------------------------------

_LINK = re.compile(r"\[[^\]]{0,120}\]\(([^)\s]+)\)")
# A link target with any of these is a placeholder or an illustration, not a path.
_PLACEHOLDER = re.compile(r"[<>\[\]{}]|\.\.\.|…")


def _dead_links(
    repo: SourceRepo,
    layout: Layout,
    res: Resolution,
    var: Variant,
    provided: dict[str, str] | None = None,
) -> list[DeadLink]:
    """Relative links of delivered Markdown that resolve in the source repo but not in the delivery.

    A link that already resolves to nothing in the source is the plugin checks'
    `LINK` to report, or an illustration; either way not this delivery's doing.
    """
    delivered: dict[str, str] = {}  # repo path -> delivered path
    for sid, rels in res.files.items():
        skill = repo.skills[sid]
        home = skill.plugin or repo.home_plugin_name()
        base = repo.rel(skill.path)
        for rel in rels:
            try:
                delivered[f"{base}/{rel}"] = layout.skill_file(home, skill.name, rel)
            except SkillshipError:
                break  # a root skill without a plugin, already reported
    for path in res.extras:
        try:
            delivered[path] = extra_dest(repo, layout, path)
        except SkillshipError:
            pass  # reported by `_check_extras`
    present = set(delivered.values()) | set(var.generated)
    dirs = {str(PurePosixPath(d).parent) for d in present}
    while True:  # every ancestor directory
        more = {str(PurePosixPath(d).parent) for d in dirs} - dirs
        if not more:
            break
        dirs |= more

    out = []
    for src, dest in delivered.items():
        if not src.endswith(".md"):
            continue
        rel_parts = PurePosixPath(src).parts
        if any(w in rel_parts[:-1] for w in EXEMPLAR_WELLS):
            continue
        text = read_text(repo, src)
        if text is None:
            continue
        for m in _LINK.finditer(text):
            target = m.group(1)
            path = target.split("#")[0]
            if (
                not path
                or ":" in path
                or path.startswith("/")
                or _PLACEHOLDER.search(path)
            ):
                continue
            source_target = _normjoin(str(PurePosixPath(src).parent), path)
            if source_target is None or not (repo.root / source_target).exists():
                continue
            dest_target = _normjoin(str(PurePosixPath(dest).parent), path)
            if dest_target in present or dest_target in dirs:
                continue
            if delivered.get(source_target) == dest:
                continue  # a file merged into this one; `connectors.retarget` points it here
            line = text.count("\n", 0, m.start()) + 1
            out.append(
                DeadLink(
                    f"{src}:{line}",
                    target,
                    _link_fix(repo, source_target, provided or {}),
                )
            )
    return out


def _normjoin(base: str, path: str) -> str | None:
    """`base/path` with `.` and `..` resolved; None when it climbs above the root."""
    parts: list[str] = []
    for part in [*PurePosixPath(base).parts, *path.split("/")]:
        if part in ("", "."):
            continue
        if part == "..":
            if not parts:
                return None
            parts.pop()
        else:
            parts.append(part)
    return "/".join(parts) or "."


def _link_fix(repo: SourceRepo, target: str, provided: dict[str, str]) -> str:
    plugin, rel = extra_source(repo, target)
    if plugin in provided:
        return (
            "reword the link in the source: the recipient has plugin "
            f"`{plugin}` from marketplace `{provided[plugin]}`, outside this delivery"
        )
    for sid, skill in repo.skills.items():
        if (target + "/").startswith(repo.rel(skill.path) + "/"):
            return f"include: [{sid}]"
    if rel in (".mcp.json", "CONNECTORS.md", "connectors") or rel.startswith(
        "connectors/"
    ):
        return "plugin-extras: {mcp: true}"
    if PurePosixPath(rel).name == "README.md":
        return "plugin-extras: {readme: true}, or reword the link in the source"
    return "reword the link in the source: the delivery has no such file"


# -- dangling mentions -------------------------------------------------------


def _dangling(repo: SourceRepo, profile: Profile, res: Resolution) -> list[Dangling]:
    acknowledged = {
        sid
        for p in profile.acknowledge
        if p not in repo.plugin_names()
        for sid in repo.match(p)
    }
    by_name: dict[str, list[str]] = defaultdict(list)
    for sid, s in repo.skills.items():
        if not s.is_shared:
            by_name[s.name].append(sid)
    provided = profile.provided
    out = []
    for sid in res.skills:
        skill = repo.skills[sid]
        for relpath in res.files[sid]:
            parts = relpath.split("/")
            if not relpath.endswith(".md") or any(
                w in parts[:-1] for w in EXEMPLAR_WELLS
            ):
                continue
            text = (
                (skill.path / relpath).read_text(encoding="utf-8").replace("\r\n", "\n")
            )
            for para in _PARAGRAPH.finditer(text):
                block = para.group(0)
                conditional = bool(_CONDITIONAL.search(block))
                for m in _MENTION.finditer(block):
                    slash, plugin, name = m.groups()
                    candidates = [
                        c
                        for c in by_name.get(name, [])
                        if not plugin or c.startswith(f"{plugin}:")
                    ]
                    if not candidates or any(c in res.skills for c in candidates):
                        continue
                    there = [c for c in candidates if repo.skills[c].plugin in provided]
                    before = block[max(0, m.start() - 8) : m.start()]
                    after = block[m.end() : m.end() + 8]
                    if not (
                        slash
                        or plugin
                        or re.match(r"\s+skills?\b", after)
                        or re.search(r"\bskills?\s+$", before)
                    ):
                        continue
                    if there:  # the recipient has it from another marketplace
                        res.provided_used.add(repo.skills[there[0]].plugin or "")
                        continue
                    ref = candidates[0]
                    if ref in acknowledged:
                        status = "acknowledged"
                    elif ref in res.suggested:
                        status = "suggested"
                    elif conditional:
                        status = "conditional"
                    else:
                        status = "blocking"
                    line = text[: para.start() + m.start()].count("\n") + 1
                    out.append(Dangling(ref, f"{sid}/{relpath}:{line}", status))
    return out


def check(res: Resolution) -> None:
    """Raise when the resolution cannot be locked."""
    problems = list(res.errors)
    for d in res.blocking:
        problems.append(f"{d.at}: names `{d.ref}`, which does not ship")
    # a problem of a layout, once, with the targets it concerns when not all share it
    found: dict[str, list[str]] = {}
    for var in res.variants:
        mine = list(var.errors)
        for d in var.dead_links:
            mine.append(
                f"{d.at}: links `{d.target}`, which the delivery does not contain -- {d.fix}"
            )
        for u in var.blocking_unflattened:
            mine.append(
                f"{u.at}: names plugin `{u.plugin}`, which flattening cannot rewrite"
            )
        for problem in mine:
            found.setdefault(problem, [])
            found[problem] += [t for t in var.targets if t not in found[problem]]
    for problem, targets in found.items():
        some = len(res.variants) > 1 and targets
        problems.append(problem + (f" (in {', '.join(targets)})" if some else ""))
    if problems:
        raise SkillshipError("cannot lock:\n" + "\n".join(f"  {p}" for p in problems))
