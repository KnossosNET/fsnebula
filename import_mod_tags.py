"""Seed Nebula's shared mod and TC tags from a Knossos modtags.json export."""

import argparse
import json

from app.controllers.mod import generate_repo, generate_private_repo
from app.mod_metadata import normalize_tags
from app.models import Mod, ModRelease


def import_tags(entries, dry_run=False):
    candidates = {}
    for entry in entries:
        mid = entry['modid']
        tags = (entry.get('filters') or []) + (entry.get('tags') or [])
        candidates[mid] = normalize_tags(candidates.get(mid, []) + tags)

    imported = 0
    for mid, tags in candidates.items():
        if not tags:
            continue
        mods = Mod.objects(mid=mid, type__in=('mod', 'tc'), __raw__={'$or': [{'tags': None}, {'tags': []}]})
        if dry_run:
            imported += mods.count()
            continue
        mod = mods.modify(new=True, set__tags=tags)
        if mod:
            imported += 1
            if ModRelease.objects(mod=mod, hidden=False, private=True).only('id').first():
                generate_private_repo(mod)

    if imported and not dry_run and not generate_repo():
        raise RuntimeError('Tags were saved, but catalog regeneration failed')
    return imported


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('file', help='Path to the legacy modtags.json')
    parser.add_argument('--dry-run', action='store_true', help='Count matching IDs without changing tags')
    args = parser.parse_args()
    with open(args.file, encoding='utf-8-sig') as stream:
        entries = json.load(stream)
    count = import_tags(entries, dry_run=args.dry_run)
    print('%s %d mod IDs' % ('Would seed' if args.dry_run else 'Seeded', count))


if __name__ == '__main__':
    main()
