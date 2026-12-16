"""Optional HA MQTT output. No image uploads or commands to the camera."""
import hashlib,json,math,os,re,sqlite3,ssl,threading,time,urllib.request,uuid
from datetime import datetime,timezone
from pathlib import Path
import paho.mqtt.client as mqtt
from capture import NoRedirect
from performance import Timings
from setup_store import Setup
from reading_format import validate

UNITS={'ft3':'ft³','m3':'m³','L':'L','gal_us':'gal','kWh':'kWh'}

def supervisor_mqtt():
    token=os.environ.get('SUPERVISOR_TOKEN','')
    if not token:raise ValueError('supervisor_token_unavailable')
    opener=urllib.request.build_opener(urllib.request.ProxyHandler({}),NoRedirect())
    request=urllib.request.Request('http://supervisor/services/mqtt',headers={'Authorization':'Bearer '+token})
    with opener.open(request,timeout=5) as response:
        body=response.read(65537)
        if len(body)>65536:raise ValueError('mqtt_service_response_too_large')
        result=json.loads(body)
    if result.get('result')!='ok' or not isinstance(result.get('data'),dict):raise ValueError('mqtt_service_unavailable')
    return broker_config(result['data'])

def broker_config(data):
    host=data.get('host');port=data.get('port');secure=data.get('ssl',False)
    if not isinstance(host,str) or not host or len(host)>253 or any(c.isspace() or c in '/@?#' for c in host):
        raise ValueError('invalid_mqtt_host')
    if type(port) not in (int,str) or (isinstance(port,str) and not re.fullmatch('[0-9]{1,5}',port)):
        raise ValueError('invalid_mqtt_port')
    try:port=int(port)
    except (ValueError,TypeError):raise ValueError('invalid_mqtt_port') from None
    if not 1<=port<=65535 or type(secure) is not bool:raise ValueError('invalid_mqtt_connection')
    if data.get('protocol','3.1.1')!='3.1.1':raise ValueError('unsupported_mqtt_protocol')
    username,password=data.get('username',''),data.get('password','')
    if not isinstance(username,str) or not isinstance(password,str) or bool(username)!=bool(password):
        raise ValueError('invalid_mqtt_credentials')
    return dict(host=host,port=port,ssl=secure,username=username,password=password)

def instance_id(directory):
    path=Path(directory)/'instance-id'
    if path.exists():
        with path.open('rb') as stream:blob=stream.read(65)
        if len(blob)>64:raise ValueError('invalid_instance_id')
        identity=blob.decode('ascii').strip()
    else:
        identity=uuid.uuid4().hex;Setup._atomic(path,(identity+'\n').encode('ascii'))
    if not re.fullmatch('[a-f0-9]{32}',identity):raise ValueError('invalid_instance_id')
    return identity

def discovery(identity,document,interval):
    # Different physical units/scales must not silently reinterpret sensor history.
    physical={'unit':document['unit'],'dials':[{k:d[k] for k in ('index','value_per_revolution')} for d in document['dials']]}
    suffix=hashlib.sha256(json.dumps(physical,sort_keys=True).encode()).hexdigest()[:16]
    unique='aiedge_'+identity+'_'+suffix
    base='aiedge/'+identity+'/'+suffix
    config={'name':'Meter reading','unique_id':unique,'state_topic':base+'/state',
            'value_template':'{{ value_json.value }}','availability_topic':base+'/availability',
            'payload_available':'online','payload_not_available':'offline','expire_after':max(90,interval*3),
            'unit_of_measurement':UNITS[document['unit']],
            'device_class':'energy' if document['unit']=='kWh' else 'volume',
            'device':{'identifiers':['aiedge_'+identity],'name':'AIEdge','manufacturer':'AIEdge','model':'Remote meter reader'},
            'json_attributes_topic':base+'/attributes'}
    # No total_increasing state class: cumulative accounting is not validated yet.
    return 'homeassistant/sensor/'+unique+'/config',base,config

def fresh_state(snapshot,max_age,clock=None):
    reading=snapshot.get('reading',{});frame=snapshot.get('latest')
    if reading.get('state')!='estimated' or not frame:return None
    value=reading.get('value')
    if type(value) not in (int,float):return None
    try:
        if not math.isfinite(value):return None
    except OverflowError:return None
    if reading.get('source_sha256')!=frame.get('sha256'):return None
    try:
        captured=datetime.fromisoformat(frame['captured_at'].replace('Z','+00:00'))
        if captured.tzinfo is None:return None
        age=((clock or datetime.now(timezone.utc))-captured).total_seconds()
    except (ValueError,TypeError,KeyError):return None
    if not 0<=age<=max_age:return None
    return {'value':reading['value'],'captured_at':frame['captured_at'],'source_sha256':frame['sha256'],
            'format_id':reading['format_id'],'accuracy_verified':False}

class MqttOutput:
    def __init__(self,directory,snapshot,interval,provider=supervisor_mqtt,client_factory=mqtt.Client,*,performance=None,clock=time.monotonic,output_mode='reading',daily=None):
        from mqtt_consumption import MODES
        if output_mode not in MODES:raise ValueError('invalid_mqtt_output_mode')
        from ha_gas_sensors import GasSensors
        self.gas_sensors=GasSensors(directory)
        self.observed_gas=None
        self.observed_error=None
        from nominal_daily import NominalPublisher
        self.nominal = NominalPublisher(self.gas_sensors.checkpoint)
        self.nominal_error = None
        self.daily=daily
        self.daily_error=None
        self.recent_error=None
        self.resumed_error=None
        self.output_mode=output_mode
        self.range_error=None
        self.last_acknowledged_estimate=None
        self.performance=performance if performance is not None else Timings()
        self.identity=instance_id(directory);self.snapshot=snapshot;self.interval=interval
        from overview_history import OverviewHistory
        self.overview_history = OverviewHistory(directory, self.identity) if output_mode == 'gas_consumption' else None
        self.overview_capacity_cfh = None
        self.overview_format = None
        self.history_topic = None
        self.overview_daily = self.overview_absolute = None
        self.chart_published = None
        self.provider=provider;self.client_factory=client_factory;self.stop=threading.Event()
        self.connected=threading.Event();self.rediscover=threading.Event();self.state='starting';self.error=None
        self.client=None;self.base=None;self.configuration=None;self.last_payload=None
        self.clock=clock;self.last_key=None;self.last_state_ack=None
        # HA numeric expiry is separate from availability. Refresh equal values
        # from current evidence, leaving one capture interval of headroom.
        self.refresh_after=max(90,interval*3)-interval
    def _discovery(self,document):
        from mqtt_consumption import configuration
        return configuration(self.identity,document,self.interval,self.output_mode,discovery)
    def _reset_dedup(self):
        self.last_payload=None;self.last_key=None;self.last_state_ack=None
        self.range_configured=False;self.range_key=None
        self.register_configured=False
        self.gas_sensors.reset_connection()
        self.nominal.sent = None
        if self.daily:self.daily.reset()
    def status(self):
        result={'state':self.state,'error':self.error}
        from published_usage import snapshot as usage_snapshot
        result['usage'] = usage_snapshot(self.daily) if self.daily and self.connected.is_set() and self.state != 'error' else {}
        if self.overview_history is not None and self.overview_format:
            result['overview_meter'] = 'gas'
            result['overview_daily_method'] = 'nominal_meter_movement_v1'
            result['overview_connected'] = self.connected.is_set() and self.state != 'error'
            result['overview_timezone'] = os.environ.get('TZ')
            if self.daily and (not result['usage'].get('daily') or not result['usage'].get('recent')):
                result['usage'].update(self.daily.chart_sources(self.overview_format, result['overview_timezone']))
            for name, saved in (('daily_nominal', self.overview_daily), ('absolute_nominal', self.overview_absolute)):
                if saved and saved[0] == self.overview_format:
                    result['usage'][name] = dict(saved[1])
            record = self.nominal.record or {}
            if record.get('movement') and result['usage'].get('daily_nominal') == record['state']:
                movement = record['movement']
                result['usage']['movement_history'] = {k:movement[k] for k in ('midnight','points','format','first_meter')}
                if movement.get('dial_from'):
                    result['usage']['movement_history'].update(dial_from=movement['dial_from'], dial_gaps=movement['dial_gaps'])
            policy = getattr(self.daily, 'evidence_policy', {}) or {}
            result['overview_policy'] = {k: policy[k] for k in ('slow_allowance_ft3',) if k in policy}
            if self.overview_capacity_cfh is not None:
                result['overview_policy']['meter_capacity_cfh'] = self.overview_capacity_cfh
            point = self.overview_history.latest(self.history_topic, self.overview_format)
            if point:
                result['usage']['historical'] = dict(point)
            if self.overview_history.save_failed:
                result['overview_history_error'] = 'checkpoint_unavailable'
        elif self.output_mode != 'gas_consumption' or self.overview_format is False:
            result['overview_meter'] = 'other'
        if self.daily_error:result['usage'].pop('daily',None)
        if self.recent_error:result['usage'].pop('recent',None)
        if self.resumed_error:result['usage'].pop('resumed',None)
        if self.resumed_error:result['resumed_error']=self.resumed_error
        if self.daily_error:result['daily_error']=self.daily_error
        if self.nominal_error:result['nominal_error']=self.nominal_error
        if self.recent_error:result['recent_error']=self.recent_error
        if self.range_error:result['range_error']=self.range_error
        if self.observed_error:result['observed_error']=self.observed_error
        return result
    def _on_connect(self,client,userdata,flags,reason,properties):
        if reason.is_failure:self.error='mqtt_connection_rejected';return
        self.connected.set();self.rediscover.set();client.subscribe('homeassistant/status',qos=1)
        if self.history_topic:
            client.subscribe(self.history_topic, qos=1)
    def _on_disconnect(self,client,userdata,flags,reason,properties):
        self.connected.clear()
        if self.state!='error':self.state='disconnected'
    def _on_message(self,client,userdata,message):
        if client is self.client and self.history_topic and message.topic == self.history_topic:
            self.overview_history.receive(self.history_topic, message.payload)
            return
        if message.topic=='homeassistant/status' and message.payload==b'online':self.rediscover.set()
    def _publish(self,topic,payload,retain=False):
        info=self.client.publish(topic,payload,qos=1,retain=retain)
        info.wait_for_publish(timeout=5)
        if not info.is_published():raise ValueError('mqtt_publish_unconfirmed')
    def connect(self,document):
        credentials=self.provider();self.configuration,self.base,self.config=self._discovery(document)
        self.history_topic = ('aiedge/history/' + self.config['unique_id'] + '_historical_estimate'
                              if self.overview_history is not None and document.get('unit') == 'ft3' else None)
        self.connected.clear()
        client=self.client_factory(mqtt.CallbackAPIVersion.VERSION2,client_id='aiedge-'+self.identity[:16],protocol=mqtt.MQTTv311)
        self.client=client
        client.on_connect=self._on_connect;client.on_disconnect=self._on_disconnect;client.on_message=self._on_message
        client.will_set(self.base+'/availability','offline',qos=1,retain=True)
        if credentials['username']:client.username_pw_set(credentials['username'],credentials['password'])
        if credentials['ssl']:client.tls_set_context(ssl.create_default_context())
        client.reconnect_delay_set(min_delay=2,max_delay=30)
        client.connect_timeout=5
        client.connect_async(credentials['host'],credentials['port'],keepalive=30);client.loop_start()
        if not self.connected.wait(8):raise ValueError('mqtt_connection_timeout')
        self._publish(self.base+'/availability','offline',True)
        self.state='connected';self._reset_dedup()
    def publish_snapshot(self,snapshot):
        snapshot=dict(snapshot)
        with self.performance.measure('mqtt_publication') as sample:
            sample.outcome=self._publish_snapshot(snapshot)
        if self.output_mode=='gas_consumption' and self.client and self.connected.is_set():
            previous_register = self.gas_sensors.absolute.sent
            try:
                self._publish_range(snapshot)
                self.range_error=None
            except Exception:
                self.range_error='range_publication_failed'
                self.range_key=None

            if self.daily:
                try:
                    self.daily.publish(self,snapshot)
                    self.daily_error=None
                except Exception:
                    self.daily_error="daily_publication_failed"
                if (snapshot.get('format') or {}).get('unit') == 'ft3':
                    from mqtt_consumption import fresh_range
                    from zoneinfo import ZoneInfo
                    try:
                        zone = ZoneInfo(os.environ['TZ'])
                        obs = fresh_range(snapshot, max(90, self.interval * 3))
                        good = self.daily.last_good if not self.daily_error else None
                        key = self.config['unique_id']
                        register = self.gas_sensors.absolute.sent
                        self.nominal.publish(self, obs, good[0] if good else None, datetime.now(zone).date(), zone.key,
                                             register[1] if register and register[0] == key else None,
                                             previous_register[1] if previous_register and previous_register[0] == key else None,
                                             store=self.daily.store, snapshot=snapshot)
                        if self.nominal.sent and self.overview_format:
                            self.overview_daily = self.overview_format, self.nominal.sent
                        self.nominal_error = None
                    except Exception:
                        self.nominal_error = 'nominal_publication_failed'
                try:
                    self.daily.recent.publish(self,snapshot)
                    self.recent_error=None
                except Exception:
                    self.recent_error="recent_publication_failed"
                try:
                    self.daily.resumed.publish(self,snapshot)
                    self.resumed_error=None
                except Exception:
                    self.resumed_error="resumed_publication_failed"

    def _publish_range(self,snapshot):
        from mqtt_consumption import fresh_range
        topic=self.base+'/segment_range'
        if not self.range_configured:
            uid=self.config['unique_id']+'_segment_range'
            discovery_config=dict(name='Gas usage range since segment start',unique_id=uid,
                device=self.config['device'],state_topic=topic,value_template="{{ value_json.label | default('unknown') }}",
                json_attributes_topic=topic,expire_after=max(90,self.interval*3),
                availability_topic=topic,availability_template="{{ 'online' if value_json.label is defined else 'offline' }}")
            self._publish('homeassistant/sensor/'+uid+'/config',json.dumps(discovery_config),True)
            self.range_configured=True
        if not self.register_configured and (snapshot.get('format') or {}).get('unit')=='ft3':
            uid=self.config['unique_id']+'_register_100ft3'
            cfg=dict(name='Gas meter register (100 ft³ resolution)',unique_id=uid,
                     device=self.config['device'],device_class='gas',unit_of_measurement='ft³',
                     state_topic=topic,value_template="{{ value_json.register_ft3 | default(none) }}",
                     json_attributes_topic=topic,expire_after=max(90,self.interval*3),
                     availability_topic=topic,availability_template="{{ 'online' if value_json.register_ft3 is defined else 'offline' }}")
            self._publish('homeassistant/sensor/'+uid+'/config',json.dumps(cfg),True)
            self.register_configured=True
        obs=fresh_range(snapshot,max(90,self.interval*3))
        if (snapshot.get("format") or {}).get("unit") == "ft3":
            self.gas_sensors.publish(self,snapshot,obs)
            delivered = self.gas_sensors.absolute.displayed
            if self.overview_format and delivered and delivered[0] == self.config['unique_id']:
                self.overview_absolute = self.overview_format, delivered[1]
        if obs is None and self.daily:
            from mqtt_consumption import publication_range
            obs=publication_range(snapshot,getattr(self.daily,'store',None),max(90,self.interval*3),getattr(self,'snapshot',None))
        prior=self.last_acknowledged_estimate
        if obs and prior and prior['segment_id']==obs['segment_id'] and prior['format_id']==obs['format_id'] and prior['event_id']<=obs['event_id']:
            obs['last_acknowledged_estimate']=prior
        key=(obs['segment_id'],obs['event_id'],obs['source_sha256'],'pending_event_id' in obs) if obs else 'offline'
        if key!=self.range_key:
            if obs and self.daily and (snapshot.get('format') or {}).get('unit') == 'ft3':
                from segment_evidence import confirmed_range
                full = confirmed_range(getattr(self.daily,'store',None),obs,snapshot['format'],max(90,self.interval*3))
                if full:
                    obs = dict(obs, full_range=full)
            self._publish(topic,json.dumps(obs or {},allow_nan=False))
            self.range_key=key
    def _publish_snapshot(self,snapshot):
        document=snapshot.get('format')
        if self.overview_history is not None:
            self.overview_format = validate(document)[1] if document and document.get('unit') == 'ft3' else False
            rate = document.get('maximum_rate_per_second') if self.overview_format else None
            self.overview_capacity_cfh = rate * 3600 if rate is not None else None
        if not document:
            if self.client and self.connected.is_set():self._publish(self.base+'/availability','offline',True)
            self._reset_dedup()
            self.state='waiting_for_format';return 'rejected'
        target,base,config=self._discovery(document)
        if not self.client or target!=self.configuration or not self.connected.is_set():
            self.close();self.connect(document)
        if self.rediscover.is_set():
            self._publish(self.configuration,json.dumps(self.config,ensure_ascii=False),True)
            self.rediscover.clear();self._reset_dedup()
        from mqtt_consumption import fresh_consumption
        state=(fresh_state if self.output_mode=='reading' else fresh_consumption)(snapshot,max(90,self.interval*3))
        self.observed_error=None
        if state is None and self.output_mode=='gas_consumption' and self.observed_gas:
            try:
                state=self.observed_gas.state(snapshot,max(90,self.interval*3),None,True)
                if state and state.get('method') == 'photo_relative_interval_origin':
                    snapshot['_observed_energy_origin'] = state
                    state = None
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, ArithmeticError):
                # A projection failure must not interrupt the other gas sensors.
                self.observed_error='observed_evidence_unavailable'
                state=None
        if state and state['format_id']!=validate(document)[1]:state=None
        snapshot['_observed_energy_interval'] = state if state and state.get('method')=='photo_relative_turn_count' else None
        if (self.observed_gas and snapshot.get('_energy_crop_head') is not None and
                not snapshot['_observed_energy_interval'] and not snapshot.get('_observed_energy_origin')):
            try:
                crop = self.observed_gas.energy_crops(snapshot,max(90,self.interval*3))
                if crop:
                    field = '_observed_energy_origin' if crop['method']=='photo_relative_interval_origin' else '_observed_energy_interval'
                    snapshot[field] = crop
            except (OSError, sqlite3.Error, ValueError, KeyError, TypeError, IndexError, ArithmeticError):
                self.observed_error='observed_evidence_unavailable'
        payload=json.dumps(state,sort_keys=True,allow_nan=False) if state else None
        if payload is None:
            if self.last_payload!='offline':self._publish(self.base+'/availability','offline',True)
            self.last_key=None;self.last_state_ack=None
            self.last_payload='offline';self.state='waiting_for_reading';return 'rejected'
        outcome='duplicate'
        # Format identity includes the reader/calibration pipeline and physical
        # interpretation. Segment changes also require a new publication, even
        # at the same value. Timestamps/hashes stay in evidence/published payload,
        # but do not by themselves make equal numeric readings different.
        key=(state['value'],state['format_id'],snapshot.get('_publication_segment_id'))
        optical=state.get('method')=='photo_relative_turn_count'
        if self.output_mode!='reading':
            key+=(state['last_reset'],)
        if optical:
            key+=(state['method'],state['event_id'],state['minimum'],state['maximum'])
        now=self.clock()
        if not math.isfinite(now):raise ValueError('invalid_publication_clock')
        refresh=(self.last_state_ack is None or now<self.last_state_ack or
                 now-self.last_state_ack>=self.refresh_after)
        if key!=self.last_key or refresh:
            # Ack the new value before advertising availability. Never retain a reading.
            try:
                self._publish(self.base+'/state',payload)
                self._publish(self.base+'/attributes',json.dumps({k:v for k,v in state.items() if k!='value'}))
                self._publish(self.base+'/availability','online',True)
            except Exception:
                # Partial delivery is uncertain; never suppress the retry.
                self._reset_dedup();raise
            self.last_payload=payload
            self.last_key=key;self.last_state_ack=self.clock()
            outcome='success'
            if self.output_mode=='gas_consumption' and state['value']>0 and not optical:
                self.last_acknowledged_estimate={k:state[k] for k in
                    ('value','event_id','source_sha256','captured_at','format_id','segment_id')}
                if self.overview_format and state['format_id'] == self.overview_format:
                    self.overview_history.acknowledge(dict(self.last_acknowledged_estimate,
                                                          segment_started_at=state['last_reset']))
            self.performance.publication_ack(snapshot.get('_timing_event_id'),state['source_sha256'])
        self.state='publishing';self.error=None
        return outcome
    def close(self):
        self._reset_dedup()
        client=self.client
        if client:
            try:
                if self.connected.is_set():self._publish(self.base+'/availability','offline',True)
            except Exception:pass
            try:client.disconnect()
            finally:client.loop_stop();self.client=None;self.connected.clear()
    def run(self):
        try:
            while not self.stop.is_set():
                try:
                    previous = self.overview_daily, self.overview_absolute
                    self.publish_snapshot(self.snapshot())
                    if self.chart_published is not None and (self.overview_daily,self.overview_absolute) != previous:
                        self.chart_published.set()
                except Exception as exc:
                    # Never expose broker responses, credentials or arbitrary exception strings.
                    self.error=str(exc) if isinstance(exc,ValueError) and re.fullmatch('[a-z_]+',str(exc)) else 'mqtt_connection_failed'
                    self.state='error';self.close()
                self.stop.wait(5 if self.state!='error' else 30)
        finally:self.close()

