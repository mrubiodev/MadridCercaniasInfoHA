"""Offline regression harness, using minimal HA adapter doubles (not real Core)."""
from __future__ import annotations
import asyncio
import io
import json
from datetime import datetime
from pathlib import Path
import ssl
import sys
import tempfile
from types import ModuleType, SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch
import zipfile
import voluptuous as vol
from PIL import Image

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))


def module(name, **kwargs):
    m=ModuleType(name)
    m.__dict__.update(kwargs)
    sys.modules[name]=m
    if "." in name:
        parent,child=name.rsplit(".",1)
        if parent in sys.modules:setattr(sys.modules[parent],child,m)
    return m


class ConfigEntry:
    def __init__(self,id): self.entry_id=id
    def __class_getitem__(cls,_): return cls
    def add_update_listener(self,listener): return listener
    def async_on_unload(self,listener): pass


class ConfigFlow:
    def __init_subclass__(cls, **kwargs): super().__init_subclass__()
    def async_show_form(self, **kw): return {"type":"form",**kw}
    async def async_set_unique_id(self,id): self.unique_id=id
    def _abort_if_unique_id_configured(self,**kw): pass
    def async_create_entry(self, **kw): return {"type":"create_entry",**kw}
    def async_abort(self, **kw): return {"type":"abort",**kw}


class Coordinator:
    def __class_getitem__(cls,_): return cls
    def __init__(self,hass,*args,**kwargs): self.hass=hass;self.data={};self.last_update_success=True
    async def async_refresh(self): pass
    async def async_shutdown(self): pass


class Entity:
    def __class_getitem__(cls,_): return cls

class Sensor(Entity): pass
class CoordinatorEntity(Entity): pass

class ConfigEntryNotReady(Exception): pass
class ServiceValidationError(Exception):
    def __init__(self,**kwargs): super().__init__(kwargs.get("translation_key"))


def selector(*args,**kwargs): return lambda v:v

def install_doubles():
    module('homeassistant'); module('homeassistant.config_entries',SOURCE_IMPORT='import',ConfigEntry=ConfigEntry,ConfigFlow=ConfigFlow,OptionsFlow=ConfigFlow,ConfigFlowResult=dict)
    module('homeassistant.core',HomeAssistant=object,callback=lambda f:f)
    module('homeassistant.exceptions',ConfigEntryNotReady=ConfigEntryNotReady,HomeAssistantError=ServiceValidationError,ServiceValidationError=ServiceValidationError)
    module('homeassistant.helpers');module('homeassistant.helpers.config_validation',string=str,ensure_list=lambda x:x if isinstance(x,list) else [x]);module('homeassistant.helpers.service',async_register_admin_service=lambda hass,domain,name,handler,**kwargs:hass.services.handlers.update({name:handler}));module('homeassistant.helpers.dispatcher',async_dispatcher_send=lambda *a:None,async_dispatcher_connect=lambda *a:None)
    module('homeassistant.helpers.update_coordinator',DataUpdateCoordinator=Coordinator,UpdateFailed=RuntimeError,CoordinatorEntity=CoordinatorEntity);module('homeassistant.helpers.aiohttp_client',async_get_clientsession=lambda _:None)
    module('homeassistant.components');module('homeassistant.components.frontend',add_extra_js_url=lambda hass,url:hass.urls.add(url),remove_extra_js_url=lambda hass,url:hass.urls.discard(url));module('homeassistant.components.http',StaticPathConfig=lambda *args:args)
    module('homeassistant.components.sensor',SensorEntity=Sensor,SensorStateClass=SimpleNamespace(MEASUREMENT='measurement'));module('homeassistant.helpers.entity',DeviceInfo=lambda **kw:kw);module('homeassistant.helpers.device_registry',DeviceEntryType=SimpleNamespace(SERVICE='service'));module('homeassistant.helpers.entity_platform',AddEntitiesCallback=object)
    module('homeassistant.helpers.selector',BooleanSelector=selector,NumberSelector=selector,NumberSelectorConfig=lambda **kw:kw,NumberSelectorMode=SimpleNamespace(BOX='box'),SelectOptionDict=dict,SelectSelector=selector,SelectSelectorConfig=lambda **kw:kw,SelectSelectorMode=SimpleNamespace(DROPDOWN='dropdown'),TextSelector=selector,TextSelectorConfig=lambda **kw:kw,TextSelectorType=SimpleNamespace(TEXT='text'))

install_doubles()
from custom_components.renfe_cercanias import async_setup, async_setup_entry, async_unload_entry, DOMAIN, KEY_COORDINATOR, KEY_EXPLORER_OWNER_ENTRY, KEY_EXPLORER_ENTITY_CREATED
from custom_components.renfe_cercanias import coordinator as co, config_flow as cf, secure_download as dl, sensor as se


def gtfs_zip(stops=True):
    files={
      "stops.txt":"stop_id,stop_name,stop_lat,stop_lon\nA,Synthetic A,40,-3\nB,Synthetic B,40.1,-3.1\n" if stops else "stop_id,stop_name,stop_lat,stop_lon\n",
      "routes.txt":"route_id,route_short_name\nr,C1\n",
      "trips.txt":"route_id,service_id,trip_id,trip_headsign\nr,day,t1,B\nr,day,t2,B\n",
      "stop_times.txt":"trip_id,arrival_time,departure_time,stop_id,stop_sequence\nt1,00:10:00,00:10:00,A,1\nt1,00:20:00,00:20:00,B,2\nt2,24:10:00,24:10:00,A,1\nt2,24:20:00,24:20:00,B,2\n",
      "calendar.txt":"service_id,monday,tuesday,wednesday,thursday,friday,saturday,sunday,start_date,end_date\nday,1,1,1,1,1,1,1,20260101,20271231\n"}
    out=io.BytesIO()
    with zipfile.ZipFile(out,'w') as archive:
        for name,value in files.items():archive.writestr(name,value)
    return out.getvalue()


class FakeHass:
    def __init__(self,directory):
        self.data={};self.urls=set();self.config=SimpleNamespace(path=lambda *args:str(Path(directory).joinpath(*args)))
        self.http=SimpleNamespace(async_register_static_paths=AsyncMock())
        self.services=SimpleNamespace(handlers={});self.services.has_service=lambda d,n:n in self.services.handlers
        self.config_entries=SimpleNamespace(async_forward_entry_setups=AsyncMock(),async_unload_platforms=AsyncMock(return_value=True),async_reload=AsyncMock(),flow=SimpleNamespace(async_init=AsyncMock()))
    async def async_add_executor_job(self,fn,*args): return await asyncio.to_thread(fn,*args)
    def async_create_task(self,coro): return asyncio.create_task(coro)


class Offline(unittest.IsolatedAsyncioTestCase):
    async def test_setup_retry_and_shared_unload(self):
        with tempfile.TemporaryDirectory() as tmp:
            h=FakeHass(tmp);await async_setup(h,{})
            self.assertEqual(len(h.services.handlers),3)
            with self.assertRaises(ServiceValidationError):await h.services.handlers['refresh_gtfs'](SimpleNamespace(data={}))
            bad=MagicMock(last_update_success=False,async_refresh=AsyncMock(),async_shutdown=AsyncMock());good=MagicMock(last_update_success=True,async_refresh=AsyncMock(),async_shutdown=AsyncMock())
            gtfs=MagicMock(ensure_gtfs=AsyncMock());a,b=ConfigEntry('a'),ConfigEntry('b')
            with patch('custom_components.renfe_cercanias.RenfeGtfsManager',return_value=gtfs),patch('custom_components.renfe_cercanias.RenfeRTCoordinator',side_effect=[bad,good]):
                with self.assertRaises(ConfigEntryNotReady):await async_setup_entry(h,a)
                self.assertNotIn(KEY_COORDINATOR,h.data[DOMAIN]);bad.async_shutdown.assert_awaited_once()
                await async_setup_entry(h,a);await async_setup_entry(h,b)
                self.assertIs(a.runtime_data.coordinator,b.runtime_data.coordinator);self.assertEqual(len(h.urls),3)
                h.config_entries.async_unload_platforms.return_value=False
                self.assertFalse(await async_unload_entry(h,a));self.assertIn('a',h.data[DOMAIN]['loaded_entries'])
                h.config_entries.async_unload_platforms.return_value=True
                self.assertTrue(await async_unload_entry(h,a));self.assertEqual(len(h.urls),3);good.async_shutdown.assert_not_awaited()
                self.assertTrue(await async_unload_entry(h,b));self.assertEqual(len(h.urls),0);good.async_shutdown.assert_awaited_once()
                self.assertEqual(len(h.services.handlers),3);h.http.async_register_static_paths.assert_awaited_once()
    async def test_explorer_reserved_owner_reload_no_pingpong(self):
        with tempfile.TemporaryDirectory() as tmp:
            h=FakeHass(tmp);await async_setup(h,{})
            good=MagicMock(last_update_success=True,async_refresh=AsyncMock(),async_shutdown=AsyncMock())
            gtfs=MagicMock(ensure_gtfs=AsyncMock());a,b=ConfigEntry('a'),ConfigEntry('b')
            with patch('custom_components.renfe_cercanias.RenfeGtfsManager',return_value=gtfs),patch('custom_components.renfe_cercanias.RenfeRTCoordinator',return_value=good),patch('custom_components.renfe_cercanias._transfer_explorer_registry') as move:
                await async_setup_entry(h,a);await async_setup_entry(h,b)
                domain=h.data[DOMAIN];domain[KEY_EXPLORER_OWNER_ENTRY]='a';domain[KEY_EXPLORER_ENTITY_CREATED]=True
                await async_unload_entry(h,a);await asyncio.sleep(0)
                move.assert_called_once_with(h,'a','b');h.config_entries.async_reload.assert_awaited_once_with('b')
                # A may be re-added before B's scheduled reload. B has not created
                # its explorer yet, so its unload must not transfer/reload A.
                await async_setup_entry(h,a);await async_unload_entry(h,b);await asyncio.sleep(0)
                h.config_entries.async_reload.assert_awaited_once();self.assertEqual(domain[KEY_EXPLORER_OWNER_ENTRY],'b')
                await async_setup_entry(h,b);self.assertEqual(len(domain['loaded_entries']),2)

    async def test_config_flow_invalid_station_and_failed_preview(self):
        with tempfile.TemporaryDirectory() as tmp:
            f=cf.RenfeCercaniasConfigFlow();f.hass=FakeHass(tmp)
            g=MagicMock(search_stops=AsyncMock(return_value=[{'stop_id':'A','name':'Synthetic'}]),ensure_gtfs=AsyncMock(),get_next_trains=AsyncMock(side_effect=RuntimeError()),get_destinations_for_stop=lambda _:[{'stop_id':'B','name':'Synthetic B'}],_get_stop_by_id_sync=lambda sid: {'stop_id':sid,'name':'Synthetic'} if sid=='A' else None)
            with patch.object(cf,'_get_gtfs',return_value=g):
                form=await f.async_step_user({'journey_name':'Test','stop_id':'unknown','line':'C1','n_trains':3});self.assertEqual(form['errors']['stop_id'],'invalid_station')
                form=await f.async_step_user({'journey_name':'Test','stop_id':'A','line':'C1','n_trains':3});self.assertEqual(form['step_id'],'destination_select')
                form=await f.async_step_destination_select({'destination_id':'B'});self.assertEqual(form['errors']['base'],'preview_error')
                form=await f.async_step_preview({'confirm_create':True});self.assertEqual(form['type'],'form')
                g.get_next_trains.side_effect=None;g.get_next_trains.return_value=[]
                form=await f.async_step_preview({'confirm_create':True});self.assertEqual(form['type'],'form');self.assertEqual(form['errors'],{})
                result=await f.async_step_preview({'confirm_create':True});self.assertEqual(result['type'],'create_entry');self.assertEqual(result['data']['stop_id'],'A')
    async def test_secure_download_and_db_midnight(self):
        with tempfile.TemporaryDirectory() as tmp:
            h=FakeHass(tmp);gtfs=co.RenfeGtfsManager(h)
            gtfs._build_db_sync(gtfs_zip());self.assertTrue(gtfs._is_db_usable())
            original=Path(gtfs._db_path).read_bytes()
            with self.assertRaises(ValueError):gtfs._build_db_sync(gtfs_zip(False))
            self.assertEqual(Path(gtfs._db_path).read_bytes(),original)
            class Night(datetime):
                @classmethod
                def now(cls,tz=None):return cls(2026,12,27,23,55,tzinfo=tz)
            with patch.object(co,'datetime',Night):
                trains=gtfs._get_next_trains_sync('A','C1',4,{},'B');self.assertEqual(trains[0]['minutes'],15.0)
            class Early(datetime):
                @classmethod
                def now(cls,tz=None):return cls(2026,12,28,0,5,tzinfo=tz)
            with patch.object(co,'datetime',Early):
                trains=gtfs._get_next_trains_sync('A','C1',4,{},'B');self.assertTrue(any(x['trip_id']=='t2' and x['minutes']==5.0 for x in trains))
        with patch.object(dl,'build_opener') as build:
            build.return_value.open.side_effect=ssl.SSLCertVerificationError('synthetic')
            with self.assertRaises(ssl.SSLCertVerificationError):dl.download_gtfs('https://example.invalid/feed')
            self.assertEqual(build.return_value.open.call_count,1)
        with self.assertRaises(ValueError):dl.download_gtfs('http://example.invalid/feed')
    def test_metadata_and_translations_brand(self):
        root=ROOT/'custom_components/renfe_cercanias';manifest=json.loads((root/'manifest.json').read_text(encoding='utf-8'));self.assertEqual(manifest['version'],'26.12.270');self.assertEqual(list(manifest),['domain','name']+sorted(set(manifest)-{'domain','name'}));self.assertEqual(manifest['requirements'],[])
        self.assertEqual(set(json.loads((root/'translations/en.json').read_text(encoding='utf-8'))),set(json.loads((root/'translations/es.json').read_text(encoding='utf-8'))))
        for name,size in [('icon.png',256),('icon@2x.png',512)]:
            with Image.open(root/'brand'/name) as image:self.assertEqual((image.format,image.size),('PNG',(size,size)))
        self.assertEqual(se._matches_line_label('C10-123','C1'),False);self.assertEqual(se._matches_line_label('C8A-123','C8'),True)

if __name__=='__main__':unittest.main()
