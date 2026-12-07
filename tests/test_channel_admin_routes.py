import importlib.util
import io
import logging
import os
import sqlite3
from pathlib import Path
import subprocess
import sys
import tempfile
import types
import unittest
import xml.etree.ElementTree as ET
from datetime import datetime, timezone
from unittest.mock import patch

from flask import Flask, request
from jinja2 import ChoiceLoader, DictLoader
from model import ChannelStore


class Settings:
    data = {}

    @classmethod
    def get(cls, key):return cls.data.get(key, '')

    @classmethod
    def set(cls, key, value):cls.data[key] = value

    @classmethod
    def to_dict(cls):return dict(cls.data)


class AdminRoutesTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.env = patch.dict(os.environ, {'HDHOMERUN_FF_EPG_DIR': self.temp.name + '/epg'})
        self.env.start()
        root = Path(__file__).resolve().parents[1]
        name = '_hdhr_admin_test'
        for key in list(sys.modules):
            if key == name or key.startswith(name + '.'):
                del sys.modules[key]
        package = types.ModuleType(name);package.__path__ = [str(root)];sys.modules[name] = package
        framework = types.ModuleType('plugin')
        framework.PluginModuleBase = type('PluginModuleBase', (), {})
        framework.ToolUtil = types.SimpleNamespace(make_apikey_url=lambda path: path + '?apikey=test-only-key')
        setup = types.ModuleType(name + '.setup')
        setup.P = types.SimpleNamespace(package_name='hdhomerun_ff', ModelSetting=Settings)
        setup.logger = logging.getLogger('hdhr-test')
        sys.modules[name + '.setup'] = setup
        with patch.dict(sys.modules, {'plugin': framework}):
            spec = importlib.util.spec_from_file_location(name + '.mod_basic', root / 'mod_basic.py')
            self.module = importlib.util.module_from_spec(spec)
            sys.modules[spec.name] = self.module
            spec.loader.exec_module(self.module)
        Settings.data = dict(self.module.ModuleBasic.db_default, basic_hdhomerun_device_id='box')
        self.store = ChannelStore(self.temp.name + '/channels.db')
        self.rows = [dict(channel_id=k,device_id='box',name='Program 3' if k=='free' else k,
                         source_url='',enabled=False,raw_data={'source':'preset_scan','flags':flags})
                     for k,flags in [('free',[]),('encrypted',['encrypted']),('control',['control']),('empty',['no data'])]]
        self.store.replace_preset_scan_channels('box',self.rows)
        self.module._store = lambda: self.store
        self.running = False
        self.module._PRESET_SCAN_RUNNER = types.SimpleNamespace(status=lambda:{'running':self.running})
        self.instance = object.__new__(self.module.ModuleBasic);self.instance.name='basic'
        self.app = Flask(__name__,template_folder=str(root/'templates'),static_folder=str(root/'static'),static_url_path='/hdhomerun_ff/static')
        self.app.jinja_loader = ChoiceLoader([self.app.jinja_loader,DictLoader({'base.html':'{% block content %}{% endblock %}'})])
        self.app.add_url_rule('/ajax/<sub>',endpoint='ajax',view_func=lambda sub:self.instance.process_ajax(sub,request),methods=['GET','POST'])
        self.app.add_url_rule('/menu/<sub>',endpoint='menu',view_func=lambda sub:self.instance.process_menu(sub,request))
        self.app.add_url_rule('/api/<sub>',endpoint='api',view_func=lambda sub:self.instance.process_api(sub,request))
        self.client=self.app.test_client()

    def tearDown(self):
        self.env.stop();self.temp.cleanup()

    def seed_epg(self, body=b'<tv><channel id="radio.example"><display-name>Radio Name</display-name></channel></tv>'):
        url='https://epg.example.test/xml?apikey=test-source-secret'
        Settings.set('basic_epg_url',url)
        class Source:
            def open(self,req,timeout):return io.BytesIO(body)
        return self.module.EPGCache().refresh(url,Source())

    def test_names_and_delete_require_post_confirmation_and_current_device(self):
        self.assertEqual(self.client.get('/ajax/set_channel_name').status_code,405)
        response=self.client.post('/ajax/set_channel_name',data={'channel_id':'free','name':'Radio Name'}).get_json()
        self.assertEqual(response['name'],'Radio Name')
        self.assertEqual(self.client.post('/ajax/delete_channel',data={'channel_id':'free'}).get_json()['ret'],'warning')
        self.running=True
        self.assertEqual(self.client.post('/ajax/delete_channel',data={'channel_id':'free','confirm':'yes'}).get_json()['ret'],'warning')
        self.assertIsNotNone(self.store.get_channel('free'))
        self.running=False
        self.store.replace_preset_scan_channels('other',[dict(self.rows[0],channel_id='other',device_id='other')])
        self.assertEqual(self.client.post('/ajax/set_channel_name',data={'channel_id':'other','name':'Wrong'}).get_json()['ret'],'warning')

    def test_bulk_endpoint_deletes_encryption_only_and_rescan_restores_it(self):
        ret=self.client.post('/ajax/delete_encrypted_channels',data={'confirm':'yes'}).get_json()
        self.assertEqual(ret['deleted'],1)
        self.assertEqual({c['channel_id'] for c in self.store.list_channels()},{'free','control','empty'})
        self.store.replace_preset_scan_channels('box',self.rows)
        self.assertIsNotNone(self.store.get_channel('encrypted'))

    def test_preview_and_device_templates_escape_names_and_bundle_player(self):
        self.store.set_name('free','<script>alert("name")</script>')
        self.seed_epg()
        response=self.client.get('/menu/preview?i=free')
        self.assertEqual(response.status_code,200)
        html=response.get_data(as_text=True)
        self.assertIn('&lt;script&gt;',html)
        self.assertNotIn('<script>alert("name")</script>',html)
        self.assertIn('/hdhomerun_ff/static/vendor/hls.light.min.js',html)
        with patch.object(self.module.ToolUtil,'make_apikey_url',return_value='http://internal:9999/hdhomerun_ff/api/preview.m3u8?apikey=test-only-key'):
            proxied=self.client.get('/menu/preview?i=free').get_data(as_text=True)
        self.assertNotIn('http://internal:9999',proxied)
        self.assertEqual(response.headers['Cache-Control'],'no-store')
        with self.client.get('/hdhomerun_ff/static/vendor/hls.light.min.js') as bundle:
            self.assertEqual(bundle.status_code,200)
        device=self.client.get('/menu/device')
        self.assertEqual(device.status_code,200)
        self.assertIn('암호화 채널만 일괄 삭제',device.get_data(as_text=True))
        self.assertIn('XMLTV EPG 주소',device.get_data(as_text=True))

    def test_preview_blocks_encryption_and_active_scan(self):
        self.assertEqual(self.client.get('/menu/preview?i=encrypted').status_code,400)
        self.running=True
        self.assertEqual(self.client.get('/menu/preview?i=free').status_code,409)
        self.assertEqual(self.client.get('/api/preview.m3u8?i=free').status_code,409)

    def test_missing_preview_channel_redirects_to_device_and_repairs_recent_menu(self):
        response=self.client.get('/menu/preview')
        self.assertEqual(response.status_code,302)
        self.assertTrue(response.headers['Location'].endswith('/hdhomerun_ff/basic/device'))
        Settings.set('recent_menu_plugin','basic|preview')
        self.instance.plugin_load()
        self.assertEqual(Settings.get('recent_menu_plugin'),'basic|device')

    def test_preview_api_can_serve_unselected_channel_without_enabling_it(self):
        playlist='#EXTM3U\n#EXTINF:2,\nsegment_000000001.ts\n'
        with patch.object(self.module.HLSManager,'get_playlist',return_value=playlist):
            response=self.client.get('/api/preview.m3u8?i=free&apikey=test-only-key')
        self.assertEqual(response.status_code,200)
        self.assertIn('hls_segment.ts',response.get_data(as_text=True))
        segment=next(line for line in response.get_data(as_text=True).splitlines() if line and not line.startswith('#'))
        self.assertTrue(segment.startswith('/hdhomerun_ff/api/hls_segment.ts'))
        self.assertFalse(self.store.get_channel('free')['selected'])
        self.assertEqual(self.store.playback_channels(),[])

    def test_epg_selection_name_and_id_reach_m3u_and_xmltv(self):
        self.seed_epg()
        result=self.client.post('/ajax/set_channel_epg',data={'channel_id':'free','epg_channel_id':'radio.example'}).get_json()
        self.assertEqual(result['name'],'Radio Name')
        result=self.client.post('/ajax/set_channel_epg',data={'channel_id':'free','epg_channel_id':'missing'}).get_json()
        self.assertEqual(result['ret'],'warning')
        response=self.client.get('/api/m3u_shyni?apikey=test-only-key')
        text=response.get_data(as_text=True)
        self.assertIn('tvg-id="radio.example"',text)
        self.assertIn('x-tvg-url="http://localhost/hdhomerun_ff/api/epg_shyni.xml?apikey=test-only-key"',text)
        self.assertNotIn('test-source-secret',text)
        with self.client.get('/api/epg.xml') as epg:
            self.assertEqual(epg.status_code,200)
            self.assertIn('attachment',epg.headers['Content-Disposition'])
            self.assertEqual(epg.headers['X-Content-Type-Options'],'nosniff')
        Settings.set('basic_epg_url','')
        cleared=self.client.post('/ajax/set_channel_epg',data={'channel_id':'free','epg_channel_id':''}).get_json()
        self.assertEqual(cleared['ret'],'success')

    def test_mapped_myepg_provider_matches_in_playlist_and_guide(self):
        self.seed_epg(b'''<?xml version="1.0"?>
          <!DOCTYPE tv SYSTEM "xmltv.dtd">
          <tv><channel id="radio.kt"><display-name>Radio Name</display-name></channel>
          <channel id="radio.sk"><display-name>Radio Name</display-name></channel>
          <programme channel="radio.sk"><title>Radio Show</title></programme></tv>''')
        self.store.set_name('free', 'Radio Name')
        self.store.set_selected('free', True)
        self.store.save_group_rules({'master_exact': {'radio name': '라디오'},
                                     '_channel_ids': {'master_exact': {'radio name': ['1']}}})
        result = self.client.post('/ajax/auto_match_epg', data={'basic_epg_provider_priority': 'SK, KT'}).get_json()
        self.assertEqual(result['matched'], 1)
        self.assertIn('tvg-id="radio.sk"', self.client.get('/api/m3u_shyni').text)
        guide = ET.fromstring(self.client.get('/api/epg_shyni.xml', buffered=True).data)
        self.assertEqual([(e.tag, e.get('id') or e.get('channel')) for e in guide],
                         [('channel', 'radio.sk'), ('programme', 'radio.sk')])

    def test_bulk_epg_reset_is_device_scoped_and_allows_rematching(self):
        self.seed_epg(b'''<tv>
          <channel id="radio.kt"><display-name>Radio Name</display-name></channel>
          <channel id="radio.sk"><display-name>Radio Name</display-name></channel>
          <programme channel="radio.sk"><title>Radio Show</title></programme></tv>''')
        self.store.set_name('free', 'Radio Name')
        self.store.set_selected('free', True)
        self.store.set_group('free', '즐겨찾기')
        self.store.set_logo('free', 'https://example.test/logo.png')
        self.store.set_channel_profile('free', 'copy')
        self.store.set_epg('free', 'radio.kt', 'Radio Name')
        self.store.set_epg('encrypted', 'radio.kt', 'Radio Name')
        self.store.replace_preset_scan_channels('other', [dict(self.rows[0], channel_id='other', device_id='other')])
        self.store.set_epg('other', 'radio.sk', 'Radio Name')
        self.store.save_group_rules({'master_exact': {'radio name': '라디오'},
                                     '_channel_ids': {'master_exact': {'radio name': ['1']}}})
        Settings.set('basic_epg_provider_priority', 'kt,sk')
        cache = self.module.EPGCache().snapshot(Settings.get('basic_epg_url'))
        settings = Settings.to_dict()

        def stored_rows():
            with sqlite3.connect(self.store.path) as db:
                db.row_factory = sqlite3.Row
                return {row['channel_id']: {key: row[key] for key in row.keys() if key != 'updated_time'}
                        for row in db.execute('SELECT * FROM hdhomerun_ff_channel')}

        before = stored_rows()
        route = '/ajax/reset_epg_matches'
        self.assertIn('EPG 매칭 전체 초기화', self.client.get('/menu/device').text)
        self.assertEqual(self.client.get(route).status_code, 405)
        self.assertEqual(self.client.post(route, data={'device_id': 'box'}).json['ret'], 'warning')
        self.assertEqual(self.client.post(route, data={'device_id': 'other', 'confirm': 'yes'}).json['ret'], 'warning')
        self.assertEqual(stored_rows(), before)

        reset = self.client.post(route, data={'device_id': 'box', 'confirm': 'yes'}).json
        self.assertEqual(reset['reset'], 2)
        self.assertEqual(reset['ret'], 'success')
        expected = {key: dict(value) for key, value in before.items()}
        for key in ('free', 'encrypted'):
            expected[key].update(epg_channel_id='', epg_channel_name='')
        self.assertEqual(stored_rows(), expected)
        self.assertEqual(Settings.to_dict(), settings)
        self.assertEqual(self.module.EPGCache().snapshot(Settings.get('basic_epg_url')), cache)
        self.assertIn('연결된 채널 0개', self.client.get('/menu/device').text)
        self.assertEqual(self.client.post(route, data={'device_id': 'box', 'confirm': 'yes'}).json['reset'], 0)
        self.assertEqual(list(ET.fromstring(self.client.get('/api/epg_shyni.xml', buffered=True).data)), [])

        rematched = self.client.post('/ajax/auto_match_epg', data={'basic_epg_provider_priority': 'SK, KT'}).json
        self.assertEqual(rematched['matched'], 1)
        self.assertEqual(self.store.get_channel('free')['epg_channel_id'], 'radio.sk')
        self.assertEqual(self.store.get_channel('other')['epg_channel_id'], 'radio.sk')
        self.assertIn('tvg-id="radio.sk"', self.client.get('/api/m3u_shyni').text)

    def test_bulk_epg_reset_works_if_source_no_longer_exists(self):
        self.store.set_epg('free', 'old.epg', 'Old Name')
        response = self.client.post('/ajax/reset_epg_matches', data={'device_id': 'box', 'confirm': 'yes'})
        self.assertEqual(response.json['reset'], 1)
        self.assertEqual(self.store.get_channel('free')['name'], 'Program 3')

    def test_shared_sheet_matches_different_scan_and_myepg_names(self):
        self.seed_epg(b'''<tv>
          <channel id="ocn.kt"><display-name>OCN Movies</display-name></channel>
          <channel id="ocn.sk"><display-name>OCN Movies</display-name></channel>
          <programme channel="ocn.kt"><title>Film</title></programme></tv>''')
        self.store.set_name('free', 'OCN 무비')
        self.store.set_selected('free', True)
        self.store.save_group_rules({
            'master_exact': {'ocn movies': '영화'},
            '_channel_ids': {'master_exact': {'ocn movies': ['1']}, 'alias_exact': {'ocn 무비': ['1']}},
        })

        result = self.client.post('/ajax/auto_match_epg', data={'basic_epg_provider_priority': 'KT, SK'}).get_json()

        self.assertEqual(result['matched'], 1)
        self.assertEqual(self.store.get_channel('free')['name'], 'OCN 무비')
        self.assertIn('tvg-id="ocn.kt"', self.client.get('/api/m3u_shyni').text)
        guide = ET.fromstring(self.client.get('/api/epg_shyni.xml', buffered=True).data)
        self.assertEqual([(e.tag, e.get('id') or e.get('channel')) for e in guide],
                         [('channel', 'ocn.kt'), ('programme', 'ocn.kt')])

    def test_channel_list_shows_matching_programme_without_fetching_upstream(self):
        self.seed_epg(b'''<tv><channel id="radio.example"><display-name>Radio</display-name></channel>
          <channel id="other"><display-name>Other</display-name></channel>
          <programme channel="radio.example" start="20261124100000 +0900" stop="20261124110000 +0900">
            <title>Morning &amp; Music</title></programme>
          <programme channel="other" start="20261124100000 +0900" stop="20261124110000 +0900">
            <title>Other device</title></programme></tv>''')
        self.store.set_epg('free', 'radio.example', 'Radio')
        self.store.replace_preset_scan_channels('another', [dict(self.rows[0], channel_id='other-device', device_id='another')])
        self.store.set_epg('other-device', 'other', 'Other')
        from epg import current_programmes

        now = datetime(2026, 11, 24, 1, 30, tzinfo=timezone.utc).timestamp()
        with patch.object(self.module, 'current_programmes', side_effect=lambda path, ids: current_programmes(path, ids, now)), \
                patch.object(self.module.EPGCache, 'refresh', side_effect=AssertionError('must read from cache')):
            result = self.client.post('/ajax/current_programmes')
        self.assertEqual(result.status_code, 200)
        self.assertEqual(result.headers['Cache-Control'], 'no-store')
        self.assertEqual(set(result.json['programmes']), {'radio.example'})
        self.assertEqual(result.json['programmes']['radio.example']['title'], 'Morning & Music')
        page = self.client.get('/menu/device').text
        self.assertIn('data-epg-id="radio.example"', page)
        self.assertIn('class="hdhr-channel-details" id="hdhr_channel_panel_', page)
        self.assertIn('출력 방식', page)
        self.assertNotIn('test-source-secret', result.text)

    def test_shyni_epg_uses_only_current_playlist_matches_and_keeps_program_details(self):
        guide = b'''<tv xmlns="urn:xmltv" source-info-url="https://epg.example.test/?apikey=test-source-secret">
          <channel id="radio&amp;local"><display-name lang="ko">Radio</display-name></channel>
          <channel id="unused"><display-name>Unused</display-name></channel>
          <channel id="lineup"><display-name>Lineup</display-name></channel>
          <channel id="other"><display-name>Other</display-name></channel>
          <programme channel="radio&amp;local" start="20261119090000 +0900" stop="20261119100000 +0900">
            <title lang="ko">Morning &amp; Music</title><desc>Daily show</desc><episode-num system="onscreen">1</episode-num>
          </programme>
          <programme channel="unused"/><programme channel="lineup"/>
          <programme channel="other"/><programme channel="stale"/>
        </tv>'''
        self.seed_epg(guide)
        self.store.replace_preset_scan_channels('box', [*self.rows,
            dict(self.rows[0], channel_id='unused'), dict(self.rows[0], channel_id='stale')])
        self.store.replace_preset_scan_channels('other', [dict(self.rows[0], channel_id='other', device_id='other')])
        self.store.replace_device_channels('box', [dict(channel_id='lineup', device_id='box',
            name='Lineup', source_url='http://192.168.2.8/auto/v1', enabled=True,
            raw_data={'source': 'native_lineup'})], source_scope='native_lineup')
        for channel, identity, selected in [('free', 'radio&local', True), ('unused', 'unused', False),
                                            ('stale', 'stale', True), ('other', 'other', True),
                                            ('lineup', 'lineup', True)]:
            self.assertTrue(self.store.set_epg(channel, identity, 'EPG name'))
            self.store.set_selected(channel, selected)

        with self.client.get('/api/epg_shyni.xml?apikey=test-only-key', buffered=True) as response:
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.mimetype, 'application/xml')
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            xml = response.get_data()
        self.assertNotIn(b'test-source-secret', xml)
        root = ET.fromstring(xml)
        self.assertEqual([e.get('id') for e in root.findall('channel')], ['radio&local'])
        self.assertEqual([e.get('channel') for e in root.findall('programme')], ['radio&local'])
        programme = root.find('programme')
        self.assertEqual(programme.get('start'), '20261119090000 +0900')
        self.assertEqual(programme.get('stop'), '20261119100000 +0900')
        self.assertEqual(programme.findtext('title'), 'Morning & Music')
        self.assertEqual(programme.find('title').get('lang'), 'ko')
        self.assertEqual(programme.findtext('episode-num'), '1')
        self.assertIn('tvg-id="radio&local"', self.client.get('/api/m3u_shyni').get_data(as_text=True))

        with self.client.get('/api/epg.xml', buffered=True) as response:
            self.assertEqual(response.get_data(), guide)
        Settings.set('basic_hdhomerun_playlist_source', 'lineup')
        with self.client.get('/api/epg_shyni.xml', buffered=True) as response:
            self.assertEqual([e.get('id') for e in ET.fromstring(response.data).findall('channel')], ['lineup'])
        self.store.set_selected('lineup', False)
        with self.client.get('/api/epg_shyni.xml', buffered=True) as response:
            self.assertEqual(list(ET.fromstring(response.data)), [])

    def test_playback_menu_exposes_filtered_epg_copy_and_missing_source_returns_404(self):
        self.assertEqual(self.client.get('/api/epg_shyni.xml').status_code, 404)
        self.seed_epg()
        response = self.client.get('/menu/playback')
        self.assertEqual(response.status_code, 200)
        self.assertIn('/hdhomerun_ff/api/epg_shyni.xml?apikey=test-only-key', response.text)
        self.assertIn('id="hdhr_epg_copy_url"', response.text)
