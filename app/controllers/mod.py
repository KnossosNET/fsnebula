import os.path
import json
import time
import hashlib
import semantic_version
import requests
from datetime import datetime
from email.message import EmailMessage
from urllib.parse import urlparse
from flask import request, jsonify, abort, url_for, render_template
from mongoengine.errors import NotUniqueError, ValidationError

from .. import app
from ..catalog import generate_repo_v2, write_catalog
from ..filelock import storage_lock
from ..helpers import verify_token, send_mail
from ..mod_metadata import (
    DLC_TYPE, TAG_TYPES, normalize_tags, reserved_mod_id, stored_dlc_target_version, tag_string,
    validate_archive_sizes, validate_dlc_id, validate_dlc_parent, validate_dlc_release, validate_dlc_tile
)
from ..models import (
    Dependency, Executable, ModArchive, ModFile, Package, ModRelease, Mod, UploadedFile, TeamMember, User,
    TEAM_OWNER, TEAM_MANAGER, TEAM_UPLOADER, TEAM_TESTER
)
from .upload import checked_upload_record


@app.route('/api/1/mod/check_id', methods={'POST'})
def check_mod_id():
    user = verify_token()
    if not user:
        abort(403)

    mid = request.form['id']
    return jsonify(result=not reserved_mod_id(mid) and not Mod.objects(mid=mid).first())


@app.route('/api/1/mod/create', methods={'POST'})
def create_mod():
    return _write_mod(create_only=True)


@app.route('/api/1/mod/update', methods={'POST'})
def update_mod():
    return _write_mod(update_only=True)


@app.route('/api/1/mod/create_or_update', methods={'POST'})
def create_or_update_mod():
    return _write_mod()


def _write_mod(create_only=False, update_only=False):
    user = verify_token()
    if not user:
        abort(403)

    meta = request.get_json()
    if not isinstance(meta, dict) or not isinstance(meta.get('id'), str) or not meta['id']:
        abort(400)

    mod = Mod.objects(mid=meta['id']).first()
    creating = mod is None
    if update_only and creating:
        abort(404)
    if creating:
        if reserved_mod_id(meta['id']):
            return jsonify(result=False, reason='reserved id')
    else:
        if create_only:
            return jsonify(result=False, reason='duplicated id')
        if not any(member.to_mongo()['user'] == user.pk and member.role <= TEAM_UPLOADER
                   for member in mod.team):
            return jsonify(result=False, reason='unauthorized')

    first_rel = None
    if meta.get('first_release'):
        try:
            first_rel = datetime.strptime(meta['first_release'], '%Y-%m-%d')
        except (ValueError, TypeError):
            pass

    if creating:
        if not isinstance(meta.get('type'), str) or not meta['type']:
            return jsonify(result=False, reason='invalid mod type')
        mod = Mod(mid=meta['id'], type=meta.get('type'), parent=meta.get('parent', 'FS2'),
                  first_release=first_rel or datetime.now(),
                  team=[TeamMember(user=user, role=TEAM_OWNER)])
    else:
        requested_type = meta.get('type', mod.type)
        if requested_type != mod.type and DLC_TYPE in (requested_type, mod.type):
            return jsonify(result=False, reason='cannot change DLC type')
        if first_rel:
            mod.first_release = first_rel

    mod.title = meta.get('title')
    try:
        if 'tags' in meta and mod.type in TAG_TYPES:
            mod.tags = normalize_tags(meta['tags'])
        if mod.type == DLC_TYPE:
            if creating:
                validate_dlc_id(mod.mid)
                validate_dlc_parent(meta.get('parent'), user)
            elif 'parent' in meta and meta['parent'] != mod.parent:
                raise ValueError('cannot change DLC parent')
            if any(meta.get(field) for field in ('logo', 'banner', 'cmdline', 'mod_flag', 'custom_build')):
                raise ValueError('unsupported DLC metadata')
            if meta.get('tile') and meta['tile'] != mod.tile:
                validate_dlc_tile(meta['tile'])

        for prop in ('logo', 'tile'):
            if prop in meta:
                image = UploadedFile.objects(checksum=meta[prop]).first() if meta[prop] else None
                if image:
                    image.make_permanent()
                setattr(mod, prop, image.checksum if image else None)
        mod.save(force_insert=creating)
    except (ValueError, ValidationError, NotUniqueError) as exc:
        return jsonify(result=False, reason=str(exc))

    if not creating:
        if ModRelease.objects(mod=mod, hidden=False, private=False).only('id').first():
            generate_repo()
        if ModRelease.objects(mod=mod, hidden=False, private=True).only('id').first():
            generate_private_repo(mod)

    return jsonify(result=True)


def _release_request():
    user = verify_token()
    if not user:
        abort(403)

    meta = request.get_json()
    if not isinstance(meta, dict) or not isinstance(meta.get('id'), str) or not isinstance(meta.get('version'), str):
        abort(400)

    mod = Mod.objects(mid=meta['id']).first()
    if not mod:
        abort(404)

    role = None
    for member in mod.team:
        if member.user == user:
            role = member.role
            break

    return meta, mod, user, 'unauthorized' if role is None or role > TEAM_UPLOADER else None


def _do_preflight(save=False, ignore_duplicate=False, release_request=None):
    meta, mod, user, error = release_request or _release_request()
    if error:
        return meta, mod, None, user, error

    try:
        if mod.type == DLC_TYPE:
            validate_dlc_release(mod, meta, user)
        validate_archive_sizes(meta)
    except ValueError as exc:
        return meta, mod, None, user, str(exc)

    if meta.get('chunked_upload', False) and mod.type != DLC_TYPE:
        release = ModRelease.objects(mod=mod, version=meta['version'], hidden=True).first()
        if release:
            return meta, mod, release, user, None

    release = ModRelease(
        mod=mod,
        version=meta['version'],
        description=meta.get('description', ''),
        release_thread=meta.get('release_thread', None),
        videos=meta.get('videos', []),
        notes=meta.get('notes', ''),
        last_update=datetime.now(),
        cmdline=meta.get('cmdline', ''),
        mod_flag=meta.get('mod_flag') or [],
        private=meta.get('private', False),
        hidden=meta.get('chunked_upload', False))

    if mod.type == 'engine':
        release.stability = meta.get('stability', 'stable')

    try:
        new_ver = semantic_version.Version(meta['version'])
    except ValueError:
        app.logger.exception('Invalid version "%s" provided during preflight check!' % meta['version'])
        return meta, mod, None, user, 'invalid version'

    if not ignore_duplicate:
        for rel in ModRelease.objects(mod=mod).only('version'):
            try:
                rv = semantic_version.Version(rel.version)
            except ValueError:
                app.logger.exception('Mod %s has an invalid version %s!' % (mod.mid, rel.version))
                continue

            if rv == new_ver:
                return meta, mod, release, user, 'duplicated version'

    img_url_allow = user.username in app.config['URLS_FOR']
    if meta.get('banner'):
        if meta['banner'].startswith('http') and img_url_allow:
            release.banner = meta['banner']
        else:
            image = UploadedFile.objects(checksum=meta['banner']).first()

            if image:
                if save:
                    image.make_permanent()

                release.banner = image.checksum

    for prop in ('screenshots', 'attachments'):
        checked = []
        for chk in meta.get(prop, []):
            if chk.startswith('http') and img_url_allow:
                checked.append(chk)
            else:
                image = UploadedFile.objects(checksum=chk).first()

                if image:
                    if save:
                        image.make_permanent()

                    checked.append(chk)

        setattr(release, prop, checked)

    return meta, mod, release, user, None


@app.route('/api/1/mod/release/preflight', methods={'POST'})
def preflight_release():
    meta, mod, rel, user, resp = _do_preflight()
    if resp is None:
        return jsonify(result=True)
    else:
        return jsonify(result=False, reason=resp)


def announce_release(release, mod):
    if mod.type == DLC_TYPE or not app.config['DISCORD_WEBHOOK']:
        return

    try:
        img = release.banner or mod.logo
        if img:
            if '://' in img:
                img = {'url': img}
            else:
                img = UploadedFile.objects(checksum=img).first()

                if img:
                    img = {'url': img.get_url()}

        if not img:
            img = None

        type_names = {
            'mod': 'Mod',
            'engine': 'Build',
            'tc': 'Total Conversion'
        }

        requests.post(app.config['DISCORD_WEBHOOK'], json={
            'username': app.config['DISCORD_NICK'],
            'avatar_url': url_for('static', filename='avatar.png', _external=True).replace('api.fsnebula', 'cf.fsnebula'),
            'embeds': [{
                'url': url_for('view_mod', mid=mod.mid, _external=True).replace('api.fsnebula', 'fsnebula'),
                'title': '%s %s %s released!' % (type_names.get(mod.type, ''), mod.title, release.version),
                'image': img
            }]
        })
    except Exception:
        app.logger.exception('Failed to execute Discord webhook!')


def _release_file_checksums(release):
    yield release.get('banner')
    yield from release.get('screenshots', [])
    yield from release.get('attachments', [])
    for package in release.get('packages', []):
        for archive in package.get('files', []):
            if not archive.get('urls'):
                yield archive.get('checksum')


def _first_release_archives(files):
    unowned = {file.checksum for file in files if not file.to_mongo().get('mod')}
    permanent = [file.checksum for file in files if file.expires == -1 and file.checksum in unowned]
    if not permanent:
        return unowned

    # Older releases may already use a permanent archive without having saved its owner.
    matches = {'$in': permanent}
    archive = {'$elemMatch': {'checksum': matches, 'urls.0': {'$exists': False}}}
    references = [{'packages.files': archive}, {'banner': matches},
                  {'screenshots': matches}, {'attachments': matches}]
    fields = ['banner', 'screenshots', 'attachments', 'packages.files.checksum', 'packages.files.urls']
    for release in ModRelease._get_collection().find({'$or': references}, fields):
        unowned.difference_update(_release_file_checksums(release))
    old_mod_refs = [{'releases.' + field: value} for ref in references for field, value in ref.items()]
    query = {'$or': [{'logo': matches}, {'tile': matches}] + old_mod_refs}
    for mod in Mod._get_collection().find(query, ['logo', 'tile'] + ['releases.' + field for field in fields]):
        unowned.difference_update((mod.get('logo'), mod.get('tile')))
        for release in mod.get('releases', []):
            unowned.difference_update(_release_file_checksums(release))
    return unowned


@app.route('/api/1/mod/release', methods={'POST'})
def create_release():
    release_request = _release_request()
    _, mod, _, error = release_request
    if mod.type == DLC_TYPE and not error:
        key = hashlib.sha256(mod.mid.encode('utf-8')).hexdigest()
        path = os.path.join(app.config['FILE_STORAGE'], 'release-locks', key)
        with storage_lock(path):
            return _create_release(release_request)
    return _create_release(release_request)


def _create_release(release_request):
    meta, mod, release, user, error = _do_preflight(save=True, release_request=release_request)
    if error:
        app.logger.error('Rejecting release for mod %s due to %s', mod.mid, error)
        return jsonify(result=False, reason=error)

    is_dlc = mod.type == DLC_TYPE
    if is_dlc and meta.get('chunked_upload') and meta.get('chunks') != ['core']:
        return jsonify(result=False, reason='DLC chunk list must contain only core')

    files = {}
    packages = []
    for pmeta in meta['packages']:
        pkg = Package(
            name=pmeta['name'],
            notes=pmeta.get('notes', ''),
            status=pmeta.get('status', 'recommended'),
            environment=pmeta.get('environment', ''),
            folder=pmeta.get('folder'),
            is_vp=pmeta.get('is_vp', False))

        for dmeta in pmeta.get('dependencies', []):
            dep = Dependency(id=dmeta['id'], version=dmeta.get('version', None), packages=dmeta.get('packages', []))
            pkg.dependencies.append(dep)

        for emeta in pmeta.get('executables', []):
            exe = Executable(file=emeta['file'], label=emeta['label'])
            pkg.executables.append(exe)

        for ameta in pmeta['files']:
            if ameta['checksum'][0] != 'sha256':
                app.logger.error('Unsupported checksum for mod %s found: %s', mod.mid, ameta['checksum'][0])
                return jsonify(result=False, reason='unsupported archive checksum')

            archive = ModArchive(filename=ameta['filename'],
                                 dest=ameta['dest'],
                                 checksum=ameta['checksum'][1],
                                 filesize=ameta['filesize'],
                                 extractedsize=ameta.get('extractedsize'))

            if 'urls' in ameta:
                if user.username not in app.config['URLS_FOR']:
                    app.logger.error('Found URLs in upload for mod %s from %s', mod.mid, user.username)
                    return jsonify(result=False, reason='urls unauthorized')

                archive.urls = ameta['urls']
            else:
                file = checked_upload_record(UploadedFile.objects(checksum=archive.checksum).first())
                if not file:
                    app.logger.error('Missing file %s (%s) for mod %s', ameta['filename'], archive.checksum, mod.mid)
                    return jsonify(result=False, reason='archive missing', archive=ameta['filename'])

                #if file.duplicate_of:
                #    orig = UploadedFile.objects(checksum=file.duplicate_of).first()
                #    if orig:
                #        check_map[ameta['filename']] = orig.vp_checksum
                #        file = orig
                #        archive.checksum = orig.checksum

                files[file.checksum] = file

            pkg.files.append(archive)

        for fmeta in pmeta['filelist']:
            #if fmeta['archive'] in check_map:
            #    fmeta['checksum'] = ['sha256', check_map[fmeta['archive']]]

            # Workaround
            if not isinstance(fmeta['checksum'], list):
                fmeta['checksum'] = ['sha256', fmeta['checksum']]

            file = ModFile(filename=fmeta['filename'],
                           archive=fmeta['archive'],
                           orig_name=fmeta['orig_name'],
                           checksum=fmeta['checksum'])

            pkg.filelist.append(file)

        packages.append(pkg)

    if is_dlc:
        release.packages = packages
    else:
        release.packages.extend(packages)

    if meta.get('chunked_upload', False):
        pkg_names = set([pkg.name for pkg in release.packages])
        if not set(meta['chunks']) - pkg_names:
            # All chunks have arrived
            release.hidden = False

    first_release = _first_release_archives(files.values())
    try:
        if is_dlc:
            release.validate()
            for file in files.values():
                file.make_permanent()
        release.save()
    except ValidationError as exc:
        app.logger.error('Failed to save release for mod %s due to %s', mod.mid, exc)
        return jsonify(result=False, reason=str(exc))

    for file in files.values():
        file.make_permanent()
        if file.checksum in first_release:
            UploadedFile._get_collection().update_one(
                {'_id': file.pk, 'mod': None}, {'$set': {'mod': mod.pk}})

    if not release.hidden:
        if release.private:
            generate_private_repo(mod)
        else:
            clear_private_repo_cache(mod)
            generate_repo()

    if not release.private and not release.hidden and not (mod.mid == 'FSO' and release.stability == 'nightly'):
        announce_release(release, mod)

    return jsonify(result=True)


@app.route('/api/1/mod/release/update', methods={'POST'})
def update_release():
    meta, mod, release, user, error = _do_preflight(save=True, ignore_duplicate=True)
    if error:
        return jsonify(result=False, reason=error)

    old_rel = ModRelease.objects(mod=mod, version=release.version).first()
    if not old_rel:
        return jsonify(result=False, reason='release missing')

    if mod.type == DLC_TYPE:
        release.hidden = old_rel.hidden
        if len(old_rel.packages) != 1 or old_rel.packages[0].name != 'core':
            return jsonify(result=False, reason='DLC release has no valid core package')

    pkg_meta = {}
    for pmeta in meta['packages']:
        pkg_meta[pmeta['name']] = pmeta

    for pkg in old_rel.packages:
        if pkg.name not in pkg_meta:
            continue

        pmeta = pkg_meta[pkg.name]

        # Update everything except for files and filelist
        pkg.notes = pmeta.get('notes', '')
        pkg.status = pmeta.get('status', 'recommended')
        pkg.environment = pmeta.get('environment', '')
        pkg.folder = pmeta.get('folder', None)
        pkg.is_vp = pmeta.get('is_vp', False)
        pkg.dependencies = []
        pkg.executables = []

        for dmeta in pmeta.get('dependencies', []):
            dep = Dependency(id=dmeta['id'], version=dmeta.get('version', None), packages=dmeta.get('packages', []))
            pkg.dependencies.append(dep)

        for emeta in pmeta.get('executables', []):
            exe = Executable(file=emeta['file'], label=emeta['label'])
            pkg.executables.append(exe)

        release.packages.append(pkg)

    # Overwrite the old release with the new one
    release.id = old_rel.id
    release.save()

    if release.private:
        generate_private_repo(mod)
        if not old_rel.private and not old_rel.hidden:
            generate_repo()
    else:
        clear_private_repo_cache(mod)
        generate_repo()

        if old_rel.private and not release.hidden:
            announce_release(release, mod)

    return jsonify(result=True)


@app.route('/api/1/mod/release/delete', methods={'POST'})
def delete_release():
    user = verify_token()
    if not user:
        abort(403)

    mod = Mod.objects(mid=request.form['mid']).first()
    if not mod:
        abort(404)

    role = None
    for mem in mod.team:
        if mem.user == user:
            role = mem.role
            break

    if role is None or role > TEAM_UPLOADER:
        return jsonify(result=False, reason='unauthorized')

    version = request.form['version']
    release = ModRelease.objects(mod=mod, version=version).first()
    if not release:
        abort(404)

    release.hidden = True
    release.save()

    if release.private:
        generate_private_repo(mod)
    else:
        clear_private_repo_cache(mod)
        generate_repo()

    return jsonify(result=True)


@app.route('/api/1/mod/release/report', methods={'POST'})
def report_release():
    user = verify_token()
    if not user:
        abort(403)

    mod = Mod.objects(mid=request.form['mid']).first()
    if not mod:
        abort(404)

    version = request.form['version']
    release = ModRelease.objects(mod=mod, version=version).first()
    if not release:
        abort(404)

    msg = EmailMessage()
    msg['To'] = app.config['ADMIN_MAIL']
    msg['Subject'] = 'FSNebula Abuse Report - %s %s' % (mod.title, version)
    msg.set_content('User: %s\nMessage:\n%s' % (user.username, request.form['message']))
    send_mail(msg)

    return jsonify(result=True)


@app.route('/api/1/mod/team/fetch', methods={'POST'})
def list_team_members():
    user = verify_token()
    if not user:
        abort(403)

    mod = Mod.objects(mid=request.form['mid']).first()
    if not mod:
        return jsonify(result=False, reason='missing')

    role = None
    for mem in mod.team:
        if mem.user == user:
            role = mem.role
            break

    if role is None or role > TEAM_MANAGER:
        return jsonify(result=False, reason='unauthorized')

    return jsonify(result=True, members=[{
        'user': mem.user.username,
        'role': mem.role
    } for mem in mod.team])


@app.route('/api/1/mod/team/update', methods={'POST'})
def update_team_members():
    user = verify_token()
    if not user:
        abort(403)

    params = request.get_json()
    if not params or 'mid' not in params or 'members' not in params:
        abort(403)

    mod = Mod.objects(mid=params['mid']).first()
    if not mod:
        abort(404)

    for mem in params['members']:
        if not isinstance(mem['user'], str):
            abort(400)

        if isinstance(mem['role'], str):
            try:
                mem['role'] = int(mem['role'])
            except ValueError:
                abort(400)

        # A role like 0.5 would pass the owner checks below and be stored as 0.
        if mem['role'] not in (TEAM_OWNER, TEAM_MANAGER, TEAM_UPLOADER, TEAM_TESTER):
            abort(400)

    role = None
    for mem in mod.team:
        if mem.user == user:
            role = mem.role
            break

    if role is None or role > TEAM_MANAGER:
        abort(403)

    if role > TEAM_OWNER:
        old_owners = [mem.user.username for mem in mod.team if mem.role <= TEAM_OWNER]
        new_owners = [mem['user'] for mem in params['members'] if mem['role'] <= TEAM_OWNER]

        old_owners.sort()
        new_owners.sort()

        if old_owners != new_owners:
            return jsonify(result=False, reason='owners_changed')

    has_owners = False
    for mem in params['members']:
        if mem['role'] <= TEAM_OWNER:
            has_owners = True
            break

    if not has_owners:
        return jsonify(result=False, reason='no_owners')

    new_members = []
    seen = set()
    for mem in params['members']:
        mem_user = User.objects(username=mem['user']).first()
        if not mem_user:
            return jsonify(result=False, reason='member_not_found', member=mem['user'])

        # Role lookups use a user's first entry; the owner checks above count any.
        if mem_user.pk in seen:
            abort(400)

        seen.add(mem_user.pk)
        new_members.append(TeamMember(user=mem_user, role=mem['role']))

    mod.team = new_members
    mod.save()
    return jsonify(result=True)


# NOTE: This is deprecated and will be removed in the future
@app.route('/api/1/mod/editable', methods={'GET'})
def get_editable_mods():
    user = verify_token()
    if not user:
        abort(403)

    mods = [mod.mid for mod in Mod.objects(__raw__={
        'team': {
            '$elemMatch': {
                'user': user.username,
                'role': {'$lte': TEAM_UPLOADER}
            }
        }
    })]
    return jsonify(result=True, mods=mods)


@app.route('/api/1/mod/is_editable', methods={'POST'})
def is_editable():
    user = verify_token()
    if not user:
        abort(403)

    mod = Mod.objects(mid=request.form['mid']).first()
    if not mod:
        return jsonify(result=True, missing=True)

    role = None
    for mem in mod.team:
        if mem.user == user:
            role = mem.role
            break

    return jsonify(result=role is not None and role <= TEAM_UPLOADER, missing=False)


@app.route('/api/1/mod/json/<mid>/<version>', methods={'GET'})
def get_mod_json(mid, version):
    exclude_fields = ('members', 'releases')
    mod = Mod.objects(mid=mid).exclude(*exclude_fields).first()
    if not mod:
        return jsonify(result=False, reason='mod_not_found')

    cond = {}

    # make sure that we don't pass some weird stuff to the db
    try:
        ver = semantic_version.Version(version)
        cond['version'] = str(ver)
    except ValueError:
        return jsonify(result=False, reason='invalid_version_string')

    try:
        repo = render_mod_list([mod], extra_cond=cond, include_dlc=True, manifest=True)

        if len(repo) < 1:
            return jsonify(result=False, reason='not_found')

        owners = []
        for mem in mod.team:
            if mem.role <= TEAM_OWNER:
                owners.append(mem.user.username)

        repo[0]['owners'] = owners

        return jsonify(result=True, mod=repo[0])
    except Exception:
        return jsonify(result=False, reason='repo_error')


@app.route('/api/1/mod/rebuild_repo', methods={'GET'})
def rebuild_repo():
    # TODO Access check
    return jsonify(result=generate_repo())


@app.route('/mods', methods={'GET'})
def list_mods():
    mods = Mod.objects(type__ne=DLC_TYPE).only('title', 'mid').select_related()
    rels = ModRelease.objects(hidden=False, private=False, mod__in=mods).only('mod').all()
    visible = set([rel.mod.id for rel in rels])
    results = []

    for mod in mods:
        if mod.id in visible:
            results.append(mod)

    results.sort(key=lambda el: el.title)
    return render_template('mod_list.html.j2', mods=results)


@app.route('/mod/<mid>', methods={'GET'})
@app.route('/mod/<mid>/<version>', methods={'GET'})
def view_mod(mid, version=None):
    mod = Mod.objects(mid=mid).first()
    if not mod or mod.type == DLC_TYPE:
        abort(404)

    cond = {
        'mod': mod,
        'hidden': False,
        'private': False
    }

    if version and version != 'all':
        cond['version'] = version

    if version != 'all':
        fields = ('banner', 'version', 'last_update', 'packages.name', 'packages.notes', 'packages.files')
    else:
        fields = ('banner', 'version', 'last_update')

    rels = list(ModRelease.objects(**cond).only(*fields).all())
    if len(rels) < 1:
        abort(404)

    rels.sort(key=lambda rel: rel.last_update)

    if not rels:
        abort(404)

    rel = rels[-1]
    banner = None

    if rel.banner:
        b = UploadedFile.objects(checksum=rel.banner).first()
        if b:
            banner = b.get_url()

    if version != 'all':
        has_mod_ini = False
        rel.reload(fields=('packages.filelist.filename'))
        for pkg in rel.packages:
            for item in pkg.filelist:
                if item['filename'] == 'mod.ini':
                    has_mod_ini = True
                    break

            if has_mod_ini:
                break

        dl_links = {}
        for pkg in rel.packages:
            for archive in pkg.files:
                if archive.urls:
                    urls = archive.urls
                else:
                    ar = UploadedFile.objects(checksum=archive.checksum).first()
                    if ar:
                        urls = [url + '/rn/' + archive.filename for url in ar.get_urls()]
                    else:
                        urls = None

                if urls:
                    dl_links[archive.checksum] = [(url, urlparse(url).netloc) for url in urls]

        return render_template('mod_install.html.j2', mod={
            'id': mod.mid,
            'title': mod.title,
            'version': rel.version,
            'last_update': rel.last_update,
            'banner': banner,
            'dl_links': dl_links,
            'packages': rel.packages,
            'has_mod_ini': has_mod_ini
        })
    else:
        return render_template('mod_versions.html.j2', versions=reversed(rels), mod={
            'id': mod.mid,
            'title': mod.title,
            'banner': banner
        })


@app.route('/api/1/mod/list_private', methods={'GET'})
def private_repo():
    user = verify_token()
    if not user:
        abort(403)

    mods = Mod.objects(__raw__={
        'team': {
            '$elemMatch': {
                'user': user.username,
                'role': {'$lte': TEAM_TESTER}
            }
        }
    }).select_related()

    include_dlc = request.args.get('include_dlc') == '1'
    repo = []
    for mod in mods:
        if mod.type == DLC_TYPE and not include_dlc:
            continue
        repo_path = os.path.join(app.config['FILE_STORAGE'], 'cache', 'mod_%s.json' % mod.id)
        #app.logger.info('Adding %s (%s)...' % (mod.title, mod.id))

        if os.path.isfile(repo_path):
            with open(repo_path, 'r') as stream:
                content = stream.read()[1:-1]
                if content != '':
                    repo.append(content)

            #app.logger.info('Now %d releases.' % len(repo))
        else:
            entries = render_mod_list([mod], private=True, include_dlc=include_dlc, manifest=True)
            rels = json.dumps(entries, separators=(',', ':'))
            write_catalog(repo_path, entries, public=False)

            content = rels[1:-1]
            if content != '':
                repo.append(content)
            #app.logger.info('Rendered. Now %d releases.' % len(repo))

    return '{"result":true,"mods":[%s]}' % ','.join(repo)

    #return json.dumps({'result': True, 'mods': repo}, separators=(',',':'))
    #return json.dumps({'result': True, 'mods': render_mod_list(mods, True)}) #, seperators=(',',':'))


@app.route('/api/1/repo/private', methods={'GET'})
def private_repo_v2():
    user = verify_token()
    if not user:
        abort(403)

    mods = Mod.objects(__raw__={
        'team': {
            '$elemMatch': {
                'user': user.username,
                'role': {'$lte': TEAM_TESTER}
            }
        }
    }).select_related()

    repo = []
    for mod in mods:
        if mod.type == DLC_TYPE:
            continue
        repo_path = os.path.join(app.config['FILE_STORAGE'], 'cache', 'mod2_%s.json' % mod.id)

        if os.path.isfile(repo_path):
            with open(repo_path, 'r') as stream:
                content = stream.read()[1:-1]
        else:
            try:
                rels = json.dumps(render_mod_list([mod], private=True, no_chksum=True), separators=(',',':'))
            except Exception:
                app.logger.exception('Failed to render private repo for mod %s!' % mod.mid)
                continue

            # Other workers may read the file while it's written
            tmp_path = '%s.%d.tmp' % (repo_path, os.getpid())
            with open(tmp_path, 'w') as stream:
                stream.write(rels)
            os.replace(tmp_path, repo_path)

            content = rels[1:-1]

        if content != '':
            repo.append(content)

    return '{"result":true,"mods":[%s]}' % ','.join(repo)


@app.route('/api/1/repo/checksums', methods={'POST'})
def fetch_checksums():
    try:
        mods = json.loads(request.form['mods'])
    except ValueError:
        abort(400)

    result = {}
    for mid, mvs in mods.items():
        mod = Mod.objects(mid=mid).first()
        mrs = (ModRelease
            .objects(m=mod, version__in=mvs, hidden=False, private=False)
            .only('version')
            .only('packages.name')
            .only('packages.filelist')
            .as_pymongo())

        result[mid] = mod_res = {}

        for r in mrs:
            mod_res[r['version']] = r['package']

    return jsonify(result=result)


@app.route('/api/1/repo/mirrors', methods={'GET'})
def get_dl_mirrors():
    return jsonify(result=app.config['DL_MIRRORS'])


def render_mod_list(mods, private=False, no_chksum=False, extra_cond=None, include_dlc=False, manifest=False):
    mods = [mod for mod in mods if include_dlc or mod.type != DLC_TYPE]
    repo = []
    files = {}
    rel_map = {}

    for rel in ModRelease.objects(hidden=False, private=private, mod__in=mods, **(extra_cond or {})).select_related(4):
        rel_map.setdefault(rel.mod.id, []).append(rel)

    # Retrieve all file references in a single query
    for mod in mods:
        if mod.logo:
            files[mod.logo] = None

        if mod.tile:
            files[mod.tile] = None

        for rel in rel_map.get(mod.id, []):
            if rel.banner:
                files[rel.banner] = None

            for csum in rel.screenshots:
                if '://' not in csum:
                    files[csum] = None

            for csum in rel.attachments:
                if '://' not in csum:
                    files[csum] = None

            for pkg in rel.packages:
                for ar in pkg.files:
                    if not ar.urls:
                        files[ar.checksum] = None

    for item in UploadedFile.objects(checksum__in=files.keys()):
        files[item.checksum] = item

    missing = []
    for item in files.values():
      if item and item.duplicate_of and item.duplicate_of not in files:
        missing.append(item.duplicate_of)

    if missing:
      for item in UploadedFile.objects(checksum__in=missing):
        files[item.checksum] = item

    for mod in mods:
        logo = files.get(mod.logo)
        tile = files.get(mod.tile)

        for rel in rel_map.get(mod.id, []):
            if rel.hidden or rel.private != private:
                continue

            if rel.banner and '://' in rel.banner:
                banner = rel.banner
            else:
                banner = files.get(rel.banner)
                if banner:
                    banner = banner.get_url()

            rmeta = {
                'id': mod.mid,
                'title': mod.title,
                'version': rel.version,
                'private': rel.private,
                'stability': rel.stability if mod.type == 'engine' else None,
                'parent': mod.parent,
                'description': rel.description,
                'logo': logo and logo.get_url() or None,
                'tile': tile and tile.get_url() or None,
                'banner': banner,
                'screenshots': [],
                'attachments': [],
                'release_thread': rel.release_thread,
                'videos': rel.videos,
                'notes': rel.notes,
                'first_release': mod.first_release.strftime('%Y-%m-%d'),
                'last_update': rel.last_update.strftime('%Y-%m-%d'),
                'cmdline': rel.cmdline,
                'mod_flag': rel.mod_flag,
                'type': mod.type,
                'packages': []
            }

            if manifest and mod.type in TAG_TYPES:
                rmeta['tags'] = tag_string(mod)

            for prop in ('screenshots', 'attachments'):
                for chk in getattr(rel, prop):
                    if '://' in chk:
                        rmeta[prop].append(chk)
                    else:
                        image = files.get(chk)
                        if image:
                            rmeta[prop].append(image.get_url())

            for pkg in rel.packages:
                pmeta = {
                    'name': pkg.name,
                    'notes': pkg.notes,
                    'status': pkg.status,
                    'dependencies': [],
                    'environment': pkg.environment,
                    'folder': pkg.folder,
                    'is_vp': pkg.is_vp,
                    'executables': [],
                    'files': [],
                    'filelist': []
                }

                for dep in pkg.dependencies:
                    pmeta['dependencies'].append({
                        'id': dep.id,
                        'version': stored_dlc_target_version(dep.version) if mod.type == DLC_TYPE else dep.version,
                        'packages': dep.packages
                    })

                for exe in pkg.executables:
                    pmeta['executables'].append({
                        'file': exe.file,
                        'label': exe.label
                    })

                vp_fix = {}
                for archive in pkg.files:
                    arfile = files.get(archive.checksum)
                    if arfile and arfile.duplicate_of:
                      rep = files[arfile.duplicate_of]
                      archive.checksum = rep.checksum
                      vp_fix[arfile.vp_checksum] = rep.vp_checksum
                      arfile = rep

                    file = {
                        'filename': archive.filename,
                        'dest': archive.dest,
                        'checksum': ('sha256', archive.checksum),
                        'filesize': archive.filesize,
                    }
                    if manifest and archive.extractedsize is not None:
                        file['extractedsize'] = archive.extractedsize

                    if not archive.urls:
                        file['urls'] = arfile.get_urls()
                    else:
                        file['urls'] = archive.urls

                    pmeta['files'].append(file)

                if not no_chksum:
                    for file in pkg.filelist:
                        if file.checksum[1] in vp_fix:
                          file.checksum[1] = vp_fix[file.checksum[1]]

                        pmeta['filelist'].append({
                            'filename': file.filename,
                            'archive': file.archive,
                            'orig_name': file.orig_name,
                            'checksum': file.checksum
                        })

                rmeta['packages'].append(pmeta)
            repo.append(rmeta)

    return repo


def render_mod_list_minimal(mods):
    mods = [mod for mod in mods if mod.type != DLC_TYPE]
    repo = []
    files = {}
    rel_map = {}

    fields = ('mod', 'version', 'stability', 'last_update')

    for rel in ModRelease.objects(hidden=False, private=False, mod__in=mods).only(*fields).select_related(4):
        rel_map.setdefault(rel.mod.id, []).append(rel)

    for mod in mods:
        if mod.tile:
            files[mod.tile] = None

    for item in UploadedFile.objects(checksum__in=files.keys()):
        files[item.checksum] = item

    missing = []
    for item in files.values():
      if item and item.duplicate_of and item.duplicate_of not in files:
        missing.append(item.duplicate_of)

    if missing:
      for item in UploadedFile.objects(checksum__in=missing):
        files[item.checksum] = item

    for mod in mods:
        tile = files.get(mod.tile)

        for rel in rel_map.get(mod.id, []):
            if rel.hidden or rel.private:
                continue

            rmeta = {
                'id': mod.mid,
                'title': mod.title,
                'version': rel.version,
                'stability': rel.stability if mod.type == 'engine' else None,
                'parent': mod.parent,
                'tile': tile and tile.get_url() or None,
                'first_release': mod.first_release.strftime('%Y-%m-%d'),
                'last_update': rel.last_update.strftime('%Y-%m-%d'),
                'type': mod.type,
            }

            repo.append(rmeta)

    return repo


def generate_repo():
    minimal_ok = _generate_repo_minimal()
    try:
        generate_repo_v2()
    except (OSError, ValueError):
        app.logger.exception('Failed to update repo_v2.json')
        return False
    return minimal_ok


def _generate_repo_minimal():
    repo_min_path = os.path.join(app.config['FILE_STORAGE'], 'public', 'repo_minimal.json')
    lock_path = repo_min_path + '.lock'
    LOCK_TIMEOUT = 600  # 10 minutes

    if os.path.isfile(lock_path):
        try:
            lock_age = time.time() - os.path.getmtime(lock_path)
        except OSError:
            lock_age = LOCK_TIMEOUT

        if lock_age < LOCK_TIMEOUT:
            app.logger.error('Skipping repo update because another update is already in progress!')
            return False
        else:
            app.logger.warning('Removing stale lock file (age: %.0f seconds).' % lock_age)
            try:
                os.unlink(lock_path)
            except OSError:
                pass

    try:
        fd = os.open(lock_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        os.close(fd)
    except FileExistsError:
        app.logger.error('Skipping repo update because another update is already in progress!')
        return False

    app.logger.info('Updating repo...')

    try:
        exclude_fields = ('members', 'team', 'releases')

        mods = Mod.objects.exclude(*exclude_fields).select_related(4)

        # minimal repo list
        repo = render_mod_list_minimal(mods)

        write_catalog(repo_min_path, {'mods': repo})
        return True

    except Exception:
        app.logger.exception('Failed to update repository data!')
        return False

    finally:
        # flag big repo as needing an update
        update_required = os.path.join(app.config['FILE_STORAGE'], 'repo_needs_update')
        open(update_required, 'w').close()

        app.logger.info('Repo update finished.')
        try:
            os.unlink(lock_path)
        except OSError:
            pass


def clear_private_repo_cache(mod):
    for pattern in ('mod_%s.json', 'mod2_%s.json'):
        path = os.path.join(app.config['FILE_STORAGE'], 'cache', pattern % mod.id)
        if os.path.isfile(path):
            os.unlink(path)


def generate_private_repo(mod):
    repo_path = os.path.join(app.config['FILE_STORAGE'], 'cache', 'mod_%s.json' % mod.id)
    repo2_path = os.path.join(app.config['FILE_STORAGE'], 'cache', 'mod2_%s.json' % mod.id)
    app.logger.info('Updating mod %s repo...' % mod.mid)

    try:
        repo = render_mod_list([mod], private=True, include_dlc=True, manifest=True)

        tmp_path = repo_path + '.tmp'
        with open(tmp_path, 'w') as stream:
            json.dump(repo, stream)
        os.replace(tmp_path, repo_path)

        repo = render_mod_list([mod], private=True, no_chksum=True)

        tmp2_path = repo2_path + '.tmp'
        with open(tmp2_path, 'w') as stream:
            json.dump(repo, stream)
        os.replace(tmp2_path, repo2_path)

    except Exception:
        app.logger.exception('Failed to update mod repository!')
        for tmp in (repo_path + '.tmp', repo2_path + '.tmp'):
            try:
                os.unlink(tmp)
            except OSError:
                pass

    app.logger.info('Mod repo finished.')

