import json
import os
import runpy
import struct
import unittest
import zlib
from unittest.mock import patch

from common import Base, REPO, UPLOADS, app, client, make_user, models, sha, upload_small
from app.catalog import generate_repo_v2
from import_mod_tags import import_tags


def read_catalog(name):
    with open(os.path.join(UPLOADS, 'public', name), encoding='utf-8') as stream:
        return json.load(stream)


class DlcCatalogTests(Base):
    def setUp(self):
        super().setUp()
        self.owner = make_user('owner')
        self.other = make_user('other')
        self.archive = b'Nebula archive for DLC integration tests'
        self.assertTrue(upload_small(self.owner, self.archive).get_json()['result'])

    def post(self, suffix, data, headers=None):
        response = client.post('/api/1/mod/' + suffix, json=data, headers=headers or self.owner)
        self.assertEqual(response.status_code, 200)
        return response.get_json()

    def mod(self, mid='sample-dlc', kind='dlc', parent='FS2', **metadata):
        return self.post('create_or_update', dict(id=mid, title=mid, type=kind, parent=parent, **metadata))

    def release(self, mid='sample-dlc', version='1.0.0', private=False, **package_fields):
        package = dict(
            name='core', status='required',
            files=[{'filename': 'test.7z', 'dest': '', 'filesize': len(self.archive),
                    'checksum': ['sha256', sha(self.archive)], 'extractedsize': 3 * 1024**3}],
            filelist=[{'filename': 'data/test.txt', 'archive': 'test.7z', 'orig_name': 'data/test.txt',
                       'checksum': ['sha256', sha(self.archive)]}],
        )
        package.update(package_fields)
        return dict(id=mid, version=version, private=private, packages=[package])

    def publish(self, **kwargs):
        self.assertTrue(self.post('release', self.release(**kwargs))['result'])

    def test_public_catalog_and_v1_manifest(self):
        self.assertTrue(self.mod(mid='retail-mod', kind='mod', tags=[' Classic ', 'classic', ''])['result'])
        self.publish(mid='retail-mod')
        self.assertTrue(self.mod(mid='standalone', kind='tc', parent=None, tags='Missions')['result'])
        self.publish(mid='standalone')
        self.assertTrue(self.mod(mid='engine', kind='engine', parent=None)['result'])
        engine = self.release(mid='engine', environment='windows && X86_64')
        engine['packages'].append(dict(engine['packages'][0], name='linux', environment='linux && X86_64'))
        engine['packages'].append(dict(engine['packages'][0], name='arm', environment='windows && X86_64'))
        engine['packages'].append(dict(engine['packages'][0], name='unknown', environment=None))
        self.assertTrue(self.post('release', engine)['result'])

        self.assertTrue(self.mod(tags=' Voice pack , audio, AUDIO ')['result'])
        self.publish(dependencies=[{'id': 'retail-mod'}])
        self.publish(version='1.1.0', dependencies=[{'id': 'FS2'}])
        self.publish(version='2.0.0', private=True)
        self.assertTrue(self.mod(mid='unreleased', kind='tc', parent=None)['result'])

        catalog = read_catalog('repo_v2.json')
        self.assertEqual(set(catalog), {'mods', 'engines', 'dlcs', 'data', 'mirrors'})
        self.assertEqual({item['id'] for item in catalog['mods']}, {'retail-mod', 'standalone'})
        self.assertEqual([entry['compatibility'] for entry in catalog['dlcs']], [['retail-mod'], ['FS2']])
        self.assertEqual(catalog['engines'][0]['compatibility'], ['windows && X86_64', 'linux && X86_64', ''])
        shared = {entry['id']: entry for entry in catalog['data']}
        self.assertEqual(len(catalog['data']), len(shared))
        self.assertNotIn('unreleased', shared)
        self.assertEqual(shared['retail-mod']['tags'], 'Classic')
        self.assertEqual(shared['standalone']['tags'], 'Missions')
        self.assertEqual(shared['sample-dlc']['tags'], 'Voice pack, audio')
        self.assertNotIn('compatibility', shared['sample-dlc'])
        self.assertEqual(catalog['mirrors'], [
            {'url': 'https://dl.example.invalid/storage', 'type': 'main'},
            {'url': 'https://cold.example.invalid/storage', 'type': 'cold'},
        ])

        detail = client.get('/api/1/mod/json/sample-dlc/1.0.0').get_json()['mod']
        self.assertEqual(detail['type'], 'dlc')
        self.assertEqual(detail['tags'], shared['sample-dlc']['tags'])
        archive = detail['packages'][0]['files'][0]
        self.assertEqual(archive['extractedsize'], 3 * 1024**3)
        self.assertEqual(archive['filesize'], len(self.archive))
        self.assertFalse(client.get('/api/1/mod/json/sample-dlc/2.0.0').get_json()['result'])
        self.assertEqual(client.get('/mod/sample-dlc').status_code, 404)
        self.assertNotIn(b'sample-dlc', client.get('/mods').data)

        runpy.run_path(os.path.join(REPO, 'gen_repo.py'), run_name='__main__')
        for filename in ('repo.json', 'repo_minimal.json'):
            legacy = read_catalog(filename)['mods']
            self.assertEqual({entry['id'] for entry in legacy}, {'retail-mod', 'standalone', 'engine'})
            self.assertTrue(all('tags' not in entry for entry in legacy))
        archives = read_catalog('repo.json')['mods'][0]['packages'][0]['files']
        self.assertTrue(all('extractedsize' not in archive for archive in archives))

    def test_private_feeds_and_visibility_changes(self):
        self.assertTrue(self.mod()['result'])
        self.publish()
        private = self.release(private=True)
        self.assertTrue(self.post('release/update', private)['result'])
        self.assertEqual(read_catalog('repo_v2.json')['dlcs'], [])

        feed = '/api/1/mod/list_private'
        self.assertEqual(json.loads(client.get(feed, headers=self.owner).data)['mods'], [])
        self.assertEqual(json.loads(client.get('/api/1/repo/private', headers=self.owner).data)['mods'], [])
        authorized = json.loads(client.get(feed + '?include_dlc=1', headers=self.owner).data)['mods']
        self.assertEqual([entry['id'] for entry in authorized], ['sample-dlc'])
        self.assertEqual(json.loads(client.get(feed + '?include_dlc=1', headers=self.other).data)['mods'], [])

        private['private'] = False
        self.assertTrue(self.post('release/update', private)['result'])
        self.assertEqual([item['version'] for item in read_catalog('repo_v2.json')['dlcs']], ['1.0.0'])
        response = client.post('/api/1/mod/release/delete', headers=self.owner,
                               data={'mid': 'sample-dlc', 'version': '1.0.0'})
        self.assertTrue(response.get_json()['result'])
        self.assertEqual(read_catalog('repo_v2.json')['dlcs'], [])

    def test_tags_and_unknown_archive_size(self):
        for kind in ('mod', 'tc', 'dlc'):
            self.assertTrue(self.mod(mid='tag-' + kind, kind=kind, tags=' One, one, Two ')['result'])
            meta = self.release(mid='tag-' + kind)
            del meta['packages'][0]['files'][0]['extractedsize']
            self.assertTrue(self.post('release', meta)['result'])
            change = dict(id='tag-' + kind, title='Changed')
            self.assertTrue(self.post('update', change)['result'])
            detail = client.get('/api/1/mod/json/tag-' + kind + '/1.0.0').get_json()['mod']
            self.assertEqual(detail['tags'], 'One, Two')
            self.assertNotIn('extractedsize', detail['packages'][0]['files'][0])
            self.assertTrue(self.post('update', dict(change, tags=''))['result'])
            shared = {entry['id']: entry for entry in read_catalog('repo_v2.json')['data']}
            self.assertEqual(shared['tag-' + kind]['tags'], '')
            self.assertFalse(self.post('update', dict(change, tags=['bad,tag']))['result'])

    def test_dlc_validation(self):
        self.assertFalse(self.mod(mid='DlC')['result'])
        self.assertFalse(self.mod(mid='../unsafe')['result'])
        self.assertFalse(self.mod(parent='missing')['result'])
        self.assertFalse(self.post('create', {'id': 'no-parent', 'type': 'dlc', 'title': 'No parent'})['result'])
        self.assertTrue(self.mod(mid='tc-root', kind='tc', parent=None)['result'])
        self.assertTrue(self.mod(parent='tc-root')['result'])
        self.assertFalse(self.post('update', dict(id='sample-dlc', title='Changed', parent='FS2'))['result'])
        self.assertFalse(self.post('update', dict(id='sample-dlc', title='Changed', type='mod'))['result'])
        self.assertTrue(self.post('release/preflight', self.release(private=True))['result'])
        self.assertFalse(self.post('release/preflight', self.release())['result'])
        self.publish(mid='tc-root')
        self.assertTrue(self.post('release/preflight', self.release(dependencies=[{'id': 'tc-root'}]))['result'])
        for selectors in ([{'id': 'FS2'}], [{'id': 'missing'}], [{'id': 'tc-root', 'version': '>=1.0.0 typo'}],
                          [{'id': 'tc-root', 'packages': ['core']}], [{'id': 'tc-root'}, {'id': 'tc-root'}]):
            with self.subTest(selectors=selectors):
                self.assertFalse(self.post('release/preflight', self.release(dependencies=selectors))['result'])
        self.assertFalse(self.post('release', self.release(name='extra'))['result'])
        self.assertFalse(self.post('release', self.release(environment='windows'))['result'])
        self.assertFalse(self.post('release', dict(self.release(), mod_flag=['sample-dlc']))['result'])
        for size in (False, -1, 2**63, '1', 1.5):
            meta = self.release()
            meta['packages'][0]['files'][0]['extractedsize'] = size
            self.assertFalse(self.post('release', meta)['result'])

    def test_dlc_target_versions_round_trip_per_release(self):
        self.assertTrue(self.mod(mid='retail-mod', kind='mod')['result'])
        self.publish(mid='retail-mod')
        self.assertTrue(self.mod()['result'])

        for version, expression, expected in (
            ('1.0.0', 'Any', None),
            ('1.1.0', '== 1.0.0', '==1.0.0'),
            ('2.0.0', '>=2.0.0 <3.0.0', '>=2.0.0 && <3.0.0'),
            ('2.1.0', '>=4.3.3&&<=4.7.3', '>=4.3.3 && <=4.7.3'),
            ('2.2.0', '>=1.0.0-aaaaaaaaa && <=1.0.0-bbbbbb', '>=1.0.0-aaaaaaaaa && <=1.0.0-bbbbbb'),
        ):
            with self.subTest(expression=expression):
                self.publish(version=version, dependencies=[{'id': 'retail-mod', 'version': expression}])
                detail = client.get(f'/api/1/mod/json/sample-dlc/{version}').get_json()['mod']
                self.assertEqual(detail['packages'][0]['dependencies'][0].get('version'), expected)

        legacy = models.ModRelease.objects(mod=models.Mod.objects.get(mid='sample-dlc'), version='2.0.0').get()
        legacy.packages[0].dependencies[0].version = '>=2.0.0 <3.0.0'
        legacy.save()
        generate_repo_v2()
        detail = client.get('/api/1/mod/json/sample-dlc/2.0.0').get_json()['mod']
        self.assertEqual(detail['packages'][0]['dependencies'][0]['version'], '>=2.0.0 && <3.0.0')

        self.assertEqual([entry['compatibility'] for entry in read_catalog('repo_v2.json')['dlcs']], [
            ['retail-mod'], ['retail-mod && ==1.0.0'], ['retail-mod && >=2.0.0 && <3.0.0'],
            ['retail-mod && >=4.3.3 && <=4.7.3'],
            ['retail-mod && >=1.0.0-aaaaaaaaa && <=1.0.0-bbbbbb'],
        ])
        for invalid in ('>=2.0.0 || <3.0.0', '&& >=2.0.0', '>=2.0.0 &&', '>=2.0.0 && && <3.0.0',
                        '>=2.0.0 <3.0.0 && <4.0.0', '1.0', '01.0.0', '>=2.0.0-01', True,
                        '>=1.0.0-' + 'a' * 30):
            with self.subTest(invalid=invalid):
                meta = self.release(version='9.0.0', dependencies=[{'id': 'retail-mod', 'version': invalid}])
                self.assertFalse(self.post('release/preflight', meta)['result'])

        update = self.release(version='2.0.0', dependencies=[{'id': 'retail-mod', 'version': 'any'}])
        self.assertTrue(self.post('release/update', update)['result'])
        updated = next(row for row in read_catalog('repo_v2.json')['dlcs'] if row['version'] == '2.0.0')
        self.assertEqual(updated['compatibility'], ['retail-mod'])

    def test_dlc_chunk_retry_and_tile_dimensions(self):
        def png(width, height):
            def chunk(name, content):
                data = name + content
                return struct.pack('>I', len(content)) + data + struct.pack('>I', zlib.crc32(data))
            header = struct.pack('>IIBBBBB', width, height, 8, 0, 0, 0, 0)
            return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header)
                    + chunk(b'IDAT', zlib.compress(bytes((width + 1) * height))) + chunk(b'IEND', b''))

        for width, expected in ((150, False), (225, True)):
            tile = png(width, 150)
            self.assertTrue(upload_small(self.owner, tile).get_json()['result'])
            self.assertEqual(self.mod(tile=sha(tile))['result'], expected)

        meta = dict(self.release(), chunked_upload=True, chunks=['core'])
        missing = self.release(version='1.0.0')
        missing['packages'][0]['files'][0]['checksum'][1] = '0' * 64
        self.assertFalse(self.post('release', dict(missing, chunked_upload=True, chunks=['core']))['result'])
        self.assertIsNone(models.ModRelease.objects.first())
        self.assertFalse(self.post('release', dict(meta, chunks=['core', 'other']))['result'])
        self.assertTrue(self.post('release', meta)['result'])
        self.assertFalse(self.post('release', meta)['result'])
        self.assertEqual(models.ModRelease.objects.count(), 1)
        self.assertEqual(read_catalog('repo_v2.json')['dlcs'][0]['compatibility'], [])

    def test_empty_cold_mirrors_publish_main_only(self):
        with patch.dict(app.config, COLD_MIRRORS=[]):
            self.assertTrue(self.mod()['result'])
            self.publish()
            catalog = read_catalog('repo_v2.json')
            self.assertEqual(catalog['mirrors'], [
                {'url': 'https://dl.example.invalid/storage', 'type': 'main'},
            ])
            self.assertEqual([entry['id'] for entry in catalog['dlcs']], ['sample-dlc'])

            models.UploadedFile.objects.get(checksum=sha(self.archive)).update(set__storage='cold')
            detail = client.get('/api/1/mod/json/sample-dlc/1.0.0').get_json()['mod']
            urls = detail['packages'][0]['files'][0]['urls']
            self.assertTrue(urls)
            self.assertTrue(all(url.startswith('https://dl.example.invalid/storage/') for url in urls))

    def test_invalid_mirrors_leave_catalog_intact(self):
        generate_repo_v2()
        original = read_catalog('repo_v2.json')
        with patch.dict(app.config):
            del app.config['COLD_MIRRORS']
            with self.assertRaisesRegex(ValueError, 'COLD_MIRRORS must be configured'):
                generate_repo_v2()
        self.assertEqual(read_catalog('repo_v2.json'), original)

        for setting, mirrors in (
            ('DL_MIRRORS', []),
            ('COLD_MIRRORS', 'https://cold.example.invalid'),
            ('COLD_MIRRORS', ['https://dl.example.invalid/storage/']),
            ('COLD_MIRRORS', ['not-a-url']),
        ):
            with self.subTest(setting=setting, mirrors=mirrors), patch.dict(app.config, {setting: mirrors}):
                with self.assertRaises(ValueError):
                    generate_repo_v2()
                self.assertEqual(read_catalog('repo_v2.json'), original)

    def test_seed_merges_legacy_keywords_and_filters(self):
        self.assertTrue(self.mod(mid='tag-mod', kind='mod', tags='Author tag')['result'])
        self.assertTrue(self.mod(mid='tag-tc', kind='tc')['result'])
        self.assertTrue(self.mod(mid='tag-dlc', kind='dlc')['result'])
        entries = [
            {'modid': 'tag-mod', 'tags': ['Keep existing']},
            {'modid': 'tag-tc', 'filters': ['Capital ships'], 'tags': ['capital ships', 'Campaign']},
            {'modid': 'tag-dlc', 'tags': ['Skip DLC']},
        ]
        self.assertEqual(import_tags(entries, dry_run=True), 1)
        self.assertEqual(import_tags(entries), 1)
        self.assertEqual(import_tags(entries), 0)
        self.assertEqual(models.Mod.objects.get(mid='tag-mod').tags, ['Author tag'])
        self.assertEqual(models.Mod.objects.get(mid='tag-tc').tags, ['Capital ships', 'Campaign'])
        self.assertFalse(models.Mod.objects.get(mid='tag-dlc').tags)


if __name__ == '__main__':
    unittest.main()
