#!/usr/bin/env python3
"""render the memory skills for one store and install, check or remove them.

The templates in skills/ name no store, folder or command. This script fills
them in from a config file and an optional policy text, so every installed
skill points at real commands. Output is deterministic: the same templates,
config and options always produce the same bytes, so a rendered copy can be
committed and verified later with --check.
"""
import argparse
import hashlib
import json
import os
import re
import shlex
import sys
import tempfile
from pathlib import Path

if sys.version_info < (3, 11):
    sys.exit('install-skills.py needs Python 3.11 or newer')

HERE = Path(__file__).resolve().parent
TEMPLATES = HERE / 'skills'
SKILLS = ('memory-recall', 'memory-capture', 'memory-review')
MANIFEST = '.install-manifest.json'
GENERATOR = 'install-skills.py'
PLACEHOLDER = re.compile(r'\{\{\s*([a-z_]+)\s*\}\}')

# like memory.py: no bytecode caches written beside the installed code, only its own folder on the path
sys.dont_write_bytecode = True
sys.path.insert(0, str(HERE))
from memory_system import config as engine_config  # noqa: E402  the one config reader, shared with memory.py


class InstallError(Exception):
    pass


def load_config(flag):
    """the engine's own resolution: --config, then MEMORY_CONFIG, then the user default."""
    path = engine_config.resolve_config_path(flag)
    if not path.is_file():
        engine = HERE / 'memory.py'
        raise InstallError(f'no config at {path}; run "python3 {engine} init" first, or pass --config')
    try:
        return engine_config.load(path)
    except engine_config.ConfigError as error:
        raise InstallError(f'{path}: {error}') from None


def show_path(path, tilde):
    """a path as a shell word; with tilde, a path under the home directory starts with ~/."""
    path = Path(path)
    if tilde:
        for home in (Path.home().absolute(), Path.home().resolve()):
            for candidate in (path, path.resolve()):
                try:
                    rest = candidate.relative_to(home).as_posix()
                except ValueError:
                    continue
                return '~' if rest == '.' else '~/' + shlex.quote(rest)
    # forward slashes on every platform: python and both Windows shells accept them, and quoting stays POSIX
    return shlex.quote(path.as_posix())


def read_policies(entries):
    """--policy FILE applies to every skill, --policy SKILL=FILE to one."""
    shared, own = [], {name: [] for name in SKILLS}
    for entry in entries or []:
        name, sep, file = entry.partition('=')
        if sep and name in SKILLS:
            target = own[name]
        elif sep and not Path(entry).expanduser().exists():
            raise InstallError(f'unknown skill {name!r} in --policy {entry!r}; use one of {", ".join(SKILLS)}')
        else:
            file, target = entry, shared
        text = Path(file).expanduser().read_text(encoding='utf-8')
        text = text.replace('\r\n', '\n').strip()
        if text:
            target.append(text)
    return {name: shared + own[name] for name in SKILLS}


def build_values(config, helper, search, tilde):
    if helper is None:
        python = 'python' if os.name == 'nt' else 'python3'
        helper = f'{python} {show_path(HERE / "memory.py", tilde)}'
        helper += f' --config {show_path(config.path, tilde)}'
    helper = helper.strip()
    search = (search or f'{helper} search').strip()
    live = config.live_folders
    archive = config.archive
    table = '\n'.join(f'| `{slug}` | {title} |' for slug, title in config.folders.items())
    offline = config.embedder in ('none', '')
    return {
        'helper': helper,
        'search': search,
        'root': show_path(config.root, tilde),
        'history': show_path(config.history, tilde),
        'folders': ', '.join(f'`{slug}`' for slug in config.folders),
        'folder_table': '| folder | title |\n|---|---|\n' + table,
        'example_path': f'{live[0]}/example-topic.md',
        'description_cap': str(config.description_cap),
        'archive_hint': (f'Notes in `{archive}/` describe retired things; look there only when the topic is historical.'
                         if archive else ''),
        'archive_rule': (f'`{archive}` holds retired topics; they are listed in `ARCHIVE.md` instead of `MEMORY.md`.'
                         if archive else 'This store has no archive folder.'),
        'embedder_line': (
            'The helper searches by keyword on this machine. Your agent can still include results in its own context.'
            if offline else
            f'Searches here also rank by meaning with the `{config.embedder}` embedder. If that is a hosted '
            'service, the query and any changed notes are sent to it; `--embedder none` keeps a search on this machine.'
        ),
    }


def render_text(text, values, policies, source):
    policy = ''
    if policies:
        policy = '## Local policy\n\n' + '\n\n'.join(policies) + '\n'
    values = dict(values, policy=policy)

    def fill(match):
        key = match.group(1)
        if key not in values:
            raise InstallError(f'{source}: unknown placeholder {{{{{key}}}}}')
        return values[key]

    out = PLACEHOLDER.sub(fill, text.replace('\r\n', '\n'))
    out = re.sub(r'\n{3,}', '\n\n', out).rstrip('\n') + '\n'
    return out


def render_skill(name, values, policies):
    """{relative path: bytes} for one skill, manifest included."""
    folder = TEMPLATES / name
    if not (folder / 'SKILL.md').is_file():
        raise InstallError(f'missing template {folder / "SKILL.md"}')
    files = {}
    for path in sorted(p for p in folder.rglob('*') if p.is_file()):
        rel = path.relative_to(folder).as_posix()
        if path.suffix != '.md' or '__pycache__' in rel:
            continue
        text = render_text(path.read_text(encoding='utf-8'), values,
                           policies if rel == 'SKILL.md' else [], f'{name}/{rel}')
        if rel == 'SKILL.md':
            text = stamp(text, name)
        files[rel] = text.encode('utf-8')
    manifest = {
        'generator': GENERATOR,
        'skill': name,
        'files': {rel: hashlib.sha256(data).hexdigest() for rel, data in files.items()},
    }
    files[MANIFEST] = (json.dumps(manifest, indent=2, sort_keys=True) + '\n').encode('utf-8')
    return files


def stamp(text, name):
    """put the generated-file notice right after the frontmatter, which must stay first."""
    if not text.startswith('---\n'):
        raise InstallError(f'{name}/SKILL.md must start with frontmatter')
    end = text.index('\n---\n', 4) + len('\n---\n')
    notice = (f'\n<!-- generated by {GENERATOR} from skills/{name}; '
              're-run the installer to change it, edits here are refused on update -->\n')
    return text[:end] + notice + text[end:]


def owned(target):
    """the manifest of an installed skill, or None when the folder is not ours."""
    path = target / MANIFEST
    refuse_links(path, target)
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or data.get('generator') != GENERATOR:
        return None
    if data.get('skill') != target.name or not isinstance(data.get('files'), dict):
        raise InstallError(f'invalid install manifest in {target}')
    for rel, digest in data['files'].items():
        if (not re.fullmatch(r'(?:[a-zA-Z0-9_-]+/)*[a-zA-Z0-9_-]+[.]md', rel)
                or not isinstance(digest, str) or not re.fullmatch('[0-9a-f]{64}', digest)):
            raise InstallError(f'invalid install manifest in {target}')
        refuse_links(target / rel, target)
    return data


def edited_files(target, manifest):
    changed = []
    for rel, digest in manifest['files'].items():
        path = target / rel
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            changed.append(rel)
    return changed


def refuse_links(target, dest):
    """never write through a symlink: it may point into a source checkout."""
    probe = target
    while True:
        if probe.is_symlink():
            raise InstallError(f'{probe} is a symlink; remove the link first, the installer writes real files')
        if probe == dest or probe.parent == probe:
            return
        probe = probe.parent


def write_atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    handle, temp = tempfile.mkstemp(prefix='.tmp-', dir=path.parent)
    try:
        with os.fdopen(handle, 'wb') as out:
            out.write(data)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def plan_install(dest, rendered, force):
    """check every skill before touching any, so a refusal leaves the destination as it was."""
    for name, files in rendered.items():
        target = dest / name
        refuse_links(target, dest)
        for rel in files:
            refuse_links(target / rel, dest)
        if not target.exists():
            continue
        manifest = owned(target)
        if manifest is None and not force:
            raise InstallError(f'{target} exists and was not installed by {GENERATOR}; move it away or pass --force')
        if manifest is not None and not force:
            for rel in set(files) - set(manifest['files']) - {MANIFEST}:
                if (target / rel).exists():
                    raise InstallError(f'{target / rel} already exists and is not managed by the installer')
            changed = edited_files(target, manifest)
            if changed:
                raise InstallError(f'{target} has local edits in {", ".join(changed)}; '
                                   'move them into a --policy file, or pass --force to overwrite')


def install(dest, rendered, force, dry_run):
    plan_install(dest, rendered, force)
    report = []
    for name, files in rendered.items():
        target = dest / name
        old = owned(target) if target.exists() else None
        for rel, data in files.items():
            path = target / rel
            if path.is_file() and path.read_bytes() == data:
                continue
            report.append(('write', path))
            if not dry_run:
                write_atomic(path, data)
        stale = set(old['files']) - set(files) if old else set()
        for rel in sorted(stale):
            path = target / rel
            if path.is_file():
                report.append(('remove', path))
                if not dry_run:
                    path.unlink()
                    prune(path.parent, target)
    return report


def remove(dest, names, force, dry_run):
    """check every skill first, so a refusal removes nothing."""
    found, report = [], []
    for name in names:
        target = dest / name
        if not target.exists() and not target.is_symlink():
            continue
        refuse_links(target, dest)
        manifest = owned(target)
        if manifest is None:
            report.append(('leave', target))
            continue
        changed = edited_files(target, manifest)
        if changed and not force:
            raise InstallError(f'{target} has local edits in {", ".join(changed)}; pass --force to remove anyway')
        found.append((target, manifest))
    for target, manifest in found:
        for rel in sorted(manifest['files']) + [MANIFEST]:
            path = target / rel
            if path.is_file():
                report.append(('remove', path))
                if not dry_run:
                    path.unlink()
                    prune(path.parent, target)
        if not dry_run and target.is_dir() and not any(target.iterdir()):
            target.rmdir()
    return report


def prune(folder, stop):
    """drop folders left empty inside a skill, up to and excluding the skill folder."""
    while folder != stop and folder.is_dir() and not any(folder.iterdir()):
        folder.rmdir()
        folder = folder.parent


def check(dest, rendered):
    problems = []
    for name, files in rendered.items():
        for rel, data in files.items():
            path = dest / name / rel
            if not path.is_file():
                problems.append(f'missing {path}')
            elif path.read_bytes() != data:
                problems.append(f'differs {path}')
    return problems


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--dest', required=True, help='skills folder, for example ~/.claude/skills or ~/.agents/skills')
    parser.add_argument('--config', help='store config; default MEMORY_CONFIG, then ~/.config/memory-system/config.toml')
    parser.add_argument('--helper', help='command prefix the skills run, replacing "python3 /path/memory.py [--config FILE]"')
    parser.add_argument('--search', help='command prefix for search, default "<helper> search"')
    parser.add_argument('--policy', action='append', metavar='[SKILL=]FILE',
                        help='Markdown inserted under "Local policy"; repeatable, SKILL= limits it to one skill')
    parser.add_argument('--skill', action='append', choices=SKILLS, help='only this skill; repeatable')
    parser.add_argument('--tilde', action='store_true', help='write paths under the home folder as ~/...')
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--check', action='store_true', help='compare installed files with a fresh render, write nothing')
    mode.add_argument('--remove', action='store_true', help='remove skills this script installed')
    parser.add_argument('--force', action='store_true', help='overwrite or remove despite local edits or a foreign folder')
    parser.add_argument('--dry-run', action='store_true', help='list what would change, write nothing')
    args = parser.parse_args(argv)
    dest = Path(args.dest).expanduser().absolute()
    names = tuple(args.skill) if args.skill else SKILLS
    try:
        if args.remove:
            report = remove(dest, names, args.force, args.dry_run)
        else:
            config = load_config(args.config)
            values = build_values(config, args.helper, args.search, args.tilde)
            policies = read_policies(args.policy)
            rendered = {name: render_skill(name, values, policies[name]) for name in names}
            if args.check:
                problems = check(dest, rendered)
                for line in problems:
                    print(line)
                print('up to date' if not problems else f'{len(problems)} file(s) out of date')
                return 1 if problems else 0
            if dest.is_symlink() and not dest.is_dir():
                raise InstallError(f'{dest} is a broken symlink')
            report = install(dest, rendered, args.force, args.dry_run)
    except (InstallError, OSError) as error:
        print(f'install-skills: {error}', file=sys.stderr)
        return 2
    verb = 'would ' if args.dry_run else ''
    for action, path in report:
        if action == 'leave':
            print(f'left alone {path}: not installed by {GENERATOR}, or already removed')
        else:
            print(f'{verb}{action} {path}')
    if not any(action != 'leave' for action, _ in report):
        print('nothing to change')
    return 0


if __name__ == '__main__':
    sys.exit(main())
