import json
import os
import tempfile
from urllib.parse import urlsplit

from . import app
from .filelock import storage_lock
from .mod_metadata import DLC_TYPE, stored_dlc_target_version, tag_string
from .models import Mod, ModRelease, UploadedFile


def write_catalog(path, catalog, public=True):
    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(mode='w', encoding='utf-8', delete=False,
                                         dir=os.path.dirname(path), prefix='.repo-') as stream:
            tmp_path = stream.name
            json.dump(catalog, stream, separators=(',', ':'))
        if public:
            os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            os.unlink(tmp_path)


def catalog_mirrors():
    mirrors = {}
    for kind, setting in (('main', 'DL_MIRRORS'), ('cold', 'COLD_MIRRORS')):
        configured = app.config.get(setting)
        if not isinstance(configured, (list, tuple)):
            raise ValueError('%s must be configured as a list of download mirrors' % setting)
        if kind == 'main' and not configured:
            raise ValueError('%s must contain at least one download mirror' % setting)
        for url in configured:
            if not isinstance(url, str):
                raise ValueError('Invalid mirror in %s' % setting)
            parsed = urlsplit(url)
            if (parsed.scheme not in ('http', 'https') or not parsed.hostname or parsed.port == 0
                    or parsed.username is not None
                    or parsed.query or parsed.fragment or any(ch.isspace() for ch in url)):
                raise ValueError('Invalid mirror base URL in %s' % setting)
            base = parsed._replace(netloc=parsed.netloc.lower(), path=parsed.path.rstrip('/')).geturl()
            if mirrors.setdefault(base, kind) != kind:
                raise ValueError('A mirror base URL cannot be both main and cold')
    return [{'url': url, 'type': kind} for url, kind in mirrors.items()]


def _write_repo_v2(path):
    catalog = {'mods': [], 'engines': [], 'dlcs': [], 'data': [], 'mirrors': catalog_mirrors()}
    groups = {'mod': 'mods', 'tc': 'mods', 'engine': 'engines', DLC_TYPE: 'dlcs'}
    mods = {mod.mid: mod for mod in Mod.objects(type__in=list(groups)).order_by('mid')
            .only('mid', 'title', 'tile', 'parent', 'first_release', 'type', 'tags').no_cache()}
    indexed_ids = set()
    public_releases = ModRelease.objects(private=False, hidden=False, mod__in=list(mods.values()))
    for release in public_releases.only('mod', 'version', 'last_update', 'stability',
                                        'packages.name', 'packages.environment', 'packages.dependencies.id',
                                        'packages.dependencies.version').no_cache():
        mod = mods[release.mod.pk]
        entry = {
            'id': mod.mid,
            'version': release.version,
            'last_update': release.last_update.strftime('%Y-%m-%d') if release.last_update else None,
        }
        if mod.type == 'engine':
            entry['stability'] = release.stability
            entry['compatibility'] = list(dict.fromkeys(
                package.environment or '' for package in release.packages))
        elif mod.type == DLC_TYPE:
            core = next((package for package in release.packages if package.name == 'core'), None)
            if core is None:
                continue
            selectors = {}
            for target in core.dependencies:
                requirement = stored_dlc_target_version(target.version)
                selector = f'{target.id} && {requirement}' if requirement else target.id
                selectors[selector] = None
            entry['compatibility'] = list(selectors)
        catalog[groups[mod.type]].append(entry)
        indexed_ids.add(mod.mid)

    tiles = {mods[mid].tile for mid in indexed_ids if mods[mid].tile}
    images = {image.checksum: image for image in UploadedFile.objects(checksum__in=list(tiles), expires=-1)}
    for mid, mod in mods.items():
        if mid not in indexed_ids:
            continue
        tile = images.get(mod.tile)
        catalog['data'].append({
            'id': mid,
            'title': mod.title,
            'tile': tile.get_url() if tile else None,
            'parent': mod.parent,
            'first_release': mod.first_release.strftime('%Y-%m-%d') if mod.first_release else None,
            'type': mod.type,
            'tags': tag_string(mod),
        })
    for group in ('mods', 'engines', 'dlcs'):
        catalog[group].sort(key=lambda entry: (entry['id'], entry['version']))
    write_catalog(path, catalog)


def generate_repo_v2():
    storage = app.config['FILE_STORAGE']
    with storage_lock(os.path.join(storage, 'repo-v2.lock')):
        _write_repo_v2(os.path.join(storage, 'public', 'repo_v2.json'))
