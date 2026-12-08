import os
import re
import struct

import imagesize

from . import app
from .models import Mod, ModRelease, TEAM_UPLOADER, UploadedFile


TAG_TYPES = ('mod', 'tc', 'dlc')
RETAIL_ROOT = 'FS2'
DLC_TYPE = 'dlc'
MAX_ARCHIVE_SIZE = 2**63 - 1
MAX_TILE_SIZE = 307200
DLC_VERSION_COMPACT_LIMIT = 32
_NUMBER = r'(?:0|[1-9][0-9]*)'
_IDENTIFIERS = r'[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*'
_VERSION = rf'{_NUMBER}\.{_NUMBER}\.{_NUMBER}(?:-(?P<pre>{_IDENTIFIERS}))?(?:\+{_IDENTIFIERS})?'
_DLC_VERSION_TERM = re.compile(rf'\s*(?P<op>==|>=|<=|=|>|<|~)?\s*(?P<version>{_VERSION})(?=\s|\Z)')


def normalize_tags(value):
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list) or any(not isinstance(tag, str) for tag in value):
        raise ValueError('invalid tags')

    tags = {}
    for tag in value:
        tag = tag.strip()
        if len(tag) > 100 or ',' in tag:
            raise ValueError('invalid tag')
        if tag:
            tags.setdefault(tag.casefold(), tag)
    return list(tags.values())


def tag_string(mod):
    return ', '.join(mod.tags or ())


def reserved_mod_id(mid):
    return isinstance(mid, str) and mid.casefold() == DLC_TYPE


def validate_dlc_id(mid):
    if not re.fullmatch(r'[a-zA-Z0-9_-]{1,100}', mid):
        raise ValueError('invalid DLC id')


def _available_target(mid, user, public):
    target = Mod.objects(mid=mid).first()
    if not target or target.type not in ('mod', 'tc') or reserved_mod_id(target.mid):
        return None

    visible = ModRelease.objects(mod=target, hidden=False, private=False).only('id').first()
    editable = not public and any(member.to_mongo()['user'] == user.pk and member.role <= TEAM_UPLOADER
                                  for member in target.team)
    if not visible and not editable:
        return None
    return target


def validate_dlc_parent(parent, user, public=False):
    if parent == RETAIL_ROOT:
        return
    target = _available_target(parent, user, public) if isinstance(parent, str) and parent else None
    if not target or target.type != 'tc':
        raise ValueError('invalid DLC parent')


def validate_dlc_tile(checksum):
    image = UploadedFile.objects(checksum=checksum).first() if isinstance(checksum, str) else None
    if not image or image.storage == 'external-image':
        raise ValueError('invalid DLC tile upload')

    path = os.path.join(app.config['FILE_STORAGE'], image.filename)
    try:
        with open(path, 'rb') as stream:
            header = stream.read(8)
        if header.startswith((b'\x89PNG\r\n\x1a\n', b'\xff\xd8\xff')):
            if os.path.getsize(path) <= MAX_TILE_SIZE and imagesize.get(path) == (225, 150):
                return
    except (OSError, ValueError, struct.error, IndexError):
        pass
    raise ValueError('DLC tile must be a 225 x 150 PNG or JPEG up to 307200 bytes')


def validate_dlc_release(mod, meta, user):
    public = not meta.get('private', False)
    validate_dlc_parent(mod.parent, user, public=public)
    if any(meta.get(field) for field in ('banner', 'logo', 'mod_flag', 'cmdline', 'custom_build', 'stability')):
        raise ValueError('unsupported DLC release metadata')

    packages = meta.get('packages')
    if not isinstance(packages, list) or len(packages) != 1 or not isinstance(packages[0], dict):
        raise ValueError('DLC requires one core package')
    core = packages[0]
    if core.get('name') != 'core' or core.get('status') != 'required':
        raise ValueError('DLC requires one required core package')
    if core.get('environment') or core.get('executables'):
        raise ValueError('unsupported DLC package metadata')

    targets = set()
    selectors = core.get('dependencies', [])
    if not isinstance(selectors, list):
        raise ValueError('invalid DLC targets')
    for selector in selectors:
        if not isinstance(selector, dict) or selector.keys() - {'id', 'version', 'packages'}:
            raise ValueError('invalid DLC target')
        mid = selector.get('id')
        if (not isinstance(mid, str) or not mid or mid in targets
                or selector.get('packages', []) != []):
            raise ValueError('invalid DLC target')

        if mid == RETAIL_ROOT:
            root = RETAIL_ROOT
        else:
            target = _available_target(mid, user, public)
            root = (target.mid if target.type == 'tc' else target.parent) if target else None
        if root != mod.parent:
            raise ValueError('invalid DLC target')
        selector['version'] = normalize_dlc_target_version(selector.get('version'))
        targets.add(mid)


def normalize_dlc_target_version(value):
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError('invalid DLC target version requirement')
    value = ' '.join(value.split())
    if not value or value.casefold() == 'any':
        return None

    parts = value.split('&&')
    terms = []
    for part in parts:
        part = part.strip()
        matches = list(_DLC_VERSION_TERM.finditer(part))
        if (not matches or (len(parts) > 1 and len(matches) != 1)
                or sum(len(match[0]) for match in matches) != len(part)):
            raise ValueError('invalid DLC target version requirement')
        for match in matches:
            if any(len(item) > 1 and item.startswith('0') and item.isdigit()
                   for item in (match['pre'] or '').split('.')):
                raise ValueError('invalid DLC target version requirement')
            op = match['op'] or ''
            terms.append(('==' if op == '=' else op) + match['version'])

    if len(' '.join(terms)) > DLC_VERSION_COMPACT_LIMIT:
        raise ValueError('DLC target version requirement exceeds 32 characters before adding &&')
    return ' && '.join(terms)


def stored_dlc_target_version(value):
    try:
        return normalize_dlc_target_version(value)
    except ValueError:
        # Keep malformed stored rules visible without failing an entire catalog or widening the match.
        return value


def validate_archive_sizes(meta):
    packages = meta.get('packages') or []
    if not isinstance(packages, list):
        raise ValueError('invalid packages')
    for package in packages:
        if not isinstance(package, dict):
            raise ValueError('invalid package')
        files = package.get('files') or []
        if not isinstance(files, list):
            raise ValueError('invalid archives')
        for archive in files:
            if not isinstance(archive, dict):
                raise ValueError('invalid archive')
            if 'extractedsize' in archive:
                size = archive['extractedsize']
                if type(size) is not int or not 0 <= size <= MAX_ARCHIVE_SIZE:
                    raise ValueError('invalid extractedsize')
