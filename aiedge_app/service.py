import argparse,json,sqlite3,threading,urllib.parse,secrets
from http.server import BaseHTTPRequestHandler
from http_server import AppHTTPServer
from pathlib import Path
from capture import Store,Camera,Collector
from capture_context import capture_context,capture_trial_context
from options import load as load_options, split_capture_schedule

def publication_state(store,recognition,reading_format,consumption,photo_register=None):
    # Capture events can share a JPEG. Match the exact accounting event, then
    # recheck admission so an older decision cannot borrow a newer timestamp.
    event,latest=store.publication_frame()
    inference=recognition.latest();reading=reading_format.evaluate(inference);saved=reading_format.status()
    if reading.get('format_id')!=saved['revision']:reading={'state':'unavailable','value':None}
    from reading_format import reconcile_reading
    accounted=consumption.status() if consumption else None
    raw_reading=reading
    reading=reconcile_reading(reading,accounted)
    after,_=store.publication_frame()
    blocked=store.publication_blocked(after)
    consumption_public=accounted if after==event and accounted and accounted.get('event_id')==event else None
    if blocked:consumption_public=None
    if blocked or after!=event or (consumption and accounted.get('event_id')!=event):
        reading={'state':'pending','value':None}
    elif consumption and accounted.get('state') not in ('anchored','estimated','within_noise','bounded','ambiguous'):
        reading={'state':'pending' if accounted.get('state') in ('pending','recovering') else 'unavailable','value':None}
    # Only an in-process admission/accounting race may retain a prior daily label.
    # Durable capture boundaries and rejected readings must still clear it.
    daily_pending = bool(not blocked and accounted and
                         accounted.get('state') in ('pending', 'recovering', 'anchored',
                                                    'estimated', 'within_noise', 'bounded', 'ambiguous')
                         and (after != event or accounted.get('event_id') != event
                              or accounted.get('state') in ('pending', 'recovering')))
    # A photo can be admitted during these reads. Use the rechecked head for
    # the processing window, without assigning its time to an older counter.
    pending_energy_head = None
    if not blocked and accounted and after is not None:
        completed = accounted.get('event_id')
        if (accounted.get('state') in ('pending','recovering') or
                type(completed) is int and completed < after or
                event != after and completed == after and accounted.get('observation_accepted') is True):
            pending_energy_head = after
    snapshot = {'_raw_meter_reading':raw_reading if not blocked and after==event else None,
            '_energy_crop_head':event if not blocked and after==event else None,
            '_pending_energy_head':pending_energy_head,
            '_absolute_anchor_pending':bool(not blocked and after==event and accounted and
                    accounted.get('reason')=='consumption_partial_requires_full_anchor' and
                    type(accounted.get('event_id')) is int and event is not None and accounted['event_id']<event),
            '_observed_publication_pending':bool(not blocked and after==event and accounted and
                    (accounted.get('state')=='pending' or (type(accounted.get('event_id')) is int and
                     event is not None and accounted['event_id']<event))),
            '_daily_publication_pending':daily_pending,'latest':latest,'reading':reading,'consumption':consumption_public,'format':saved['format'],'_timing_event_id':event,
            '_publication_segment_id':accounted.get('segment_id') if accounted else None}
    # Keep the waiting event's identity private. When recognition trails the
    # capture queue it cannot be the new photo's reading or advance Energy.
    if (not blocked and event is not None and after == event and accounted
            and accounted.get('state') == 'pending'
            and type(accounted.get('event_id')) is int and accounted['event_id'] < event
            and accounted.get('reason') in ('consumption_waiting_for_recognition',
                                           'consumption_waiting_for_latest_capture')):
        snapshot['_pending_range'] = {key: accounted.get(key) for key in (
            'state', 'reason', 'event_id', 'source_sha256', 'format_id', 'segment_id', 'observation_context')}
    if photo_register is not None and consumption_public is not None:
        snapshot['_photo_register'] = photo_register.check(snapshot, inference)
    return snapshot

def mqtt_publication_state(store, recognition, reading_format, consumption, photo_register=None):
    snapshot = publication_state(store, recognition, reading_format, consumption, photo_register)
    first = snapshot['_timing_event_id']
    last = snapshot['_pending_energy_head']
    if type(first) is int and type(last) is int and first < last:
        # A frame arrived during assembly. Rebuild once from scratch, including
        # admission, format and accounting. Never splice the two snapshots.
        return publication_state(store, recognition, reading_format, consumption, photo_register)
    return snapshot

def handler(store,ingress,collector,recognition=None,setup=None,reading_format=None,mqtt_output=None,configuration=None,consumption=None,consumption_error=None,reviews=None,camera_setup=None,archive=None,trial=None,retention=None,gas_trend=None,gas_periods=None,chart_hours=None):
    from review_store import ReviewConflict
    from archive import ArchiveConflict
    from tracked_bounds import TrackedBounds
    tracked = TrackedBounds(store)
    from collections import deque
    from meter_history import millis
    from datetime import datetime as capture_time
    chart_heads = deque(maxlen=16)
    head_lock = threading.Lock()

    def remember_chart(mqtt):
        from chart_hours import chart_head
        usage=mqtt.get('usage') or {}
        head=chart_head(usage)
        if head.get('event_id') and head.get('measured_at'):
            key=millis(capture_time.fromisoformat(head['measured_at']))
            with head_lock:
                if not chart_heads or chart_heads[-1][0]!=key:
                    chart_heads.append((key,usage))

    def chart_usage(end):
        with head_lock:
            return next((usage for key,usage in reversed(chart_heads) if key==end),None)
    token=secrets.token_urlsafe(32)
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args):pass
        def allowed(self):
            if ingress:return self.client_address[0]=='172.30.32.2'
            try:host=urllib.parse.urlsplit('//'+self.headers.get('Host','')).hostname
            except ValueError:return False
            return self.client_address[0]=='127.0.0.1' and host in ('127.0.0.1','localhost')
        def reply(self,payload,status=200):
            body=json.dumps(payload,allow_nan=False).encode();self.send_response(status)
            self.send_header('Content-Type','application/json');self.send_header('Cache-Control','no-store');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body)
        def reject_post(self):
            # A small POST body can still be arriving when access is rejected.
            # Drain it briefly so TCP close does not turn a 403 into a reset.
            try:
                length=int(self.headers.get('Content-Length','0'))
                if 0<length<=4096 and not self.headers.get('Transfer-Encoding'):
                    self.connection.settimeout(.025);self.rfile.read(length)
            except (OSError,ValueError):pass
            self.send_error(403)
        def do_POST(self):
            if not self.allowed() or not secrets.compare_digest(self.headers.get('X-AIEdge-Setup',''),token):self.reject_post();return
            if setup is None:self.reply({'error':'Calibration runtime is not configured.'},503);return
            route=urllib.parse.urlsplit(self.path).path
            if route in ('/api/setup/meter','/api/setup/reference','/api/setup/save','/api/setup/image-edit','/api/reading-format'):
                from event_mode import edit_allowed
                try:edit_allowed(recognition)
                except ValueError as exc:self.reply({'error':str(exc),'code':'event_selection_restart_required'},409);return
            if route not in ('/api/setup/meter','/api/setup/reference','/api/setup/save','/api/setup/suggest-markers','/api/setup/image-edit','/api/setup/image-preview','/api/reading-format','/api/reviews','/api/camera-setup','/api/camera-login-check','/api/archive','/api/retention','/api/chart-photo-recovery','/api/capture-trial','/api/capture-continuation'):self.send_error(404);return
            try:
                self.connection.settimeout(10)
                length=int(self.headers.get('Content-Length','0'))
                limit=4*1024*1024 if route in ('/api/setup/reference','/api/chart-photo-recovery') else 262144
                if not 0<length<=limit or self.headers.get('Transfer-Encoding'):raise ValueError('Invalid request size.')
                body=self.rfile.read(length)
                if len(body)!=length:raise ValueError('Incomplete request.')
                if route=='/api/chart-photo-recovery':
                    if retention is None:self.reply({'error':'retention_unavailable'},503);return
                    if self.headers.get_content_type()!='image/jpeg':raise ValueError('JPEG required')
                    self.reply(retention.recover_chart_photo(body));return
                if route.endswith('/reference'):
                    digest=setup.add_reference(body);self.reply({'reference_sha256':digest});return
                if self.headers.get_content_type()!='application/json':raise ValueError('JSON request required.')
                if route in ('/api/setup/image-edit','/api/setup/image-preview'):
                    from image_edit import Edit,strict_json
                    data=strict_json(body)
                    expected={'reference_sha256','edit','revision'} if route.endswith('/image-edit') else {'reference_sha256','edit'}
                    if not isinstance(data,dict) or set(data)!=expected:raise ValueError('image_edit_invalid')
                    if route.endswith('/image-edit'):
                        result=setup.save_image_edit(data['reference_sha256'],data['edit'],data['revision'])
                        self.reply(result);return
                    import hashlib
                    edit=Edit(data['edit']);reference=setup.reference(data['reference_sha256']);preview=edit.render(reference)
                    self.send_response(200)
                    for name,value in {'Content-Type':'image/png','Cache-Control':'no-store',
                                       'X-Content-Type-Options':'nosniff','Content-Length':str(len(preview)),
                                       'X-AIEdge-Source-SHA256':data['reference_sha256'],
                                       'X-AIEdge-Edit-SHA256':edit.sha256,
                                       'X-AIEdge-Preview-SHA256':hashlib.sha256(preview).hexdigest()}.items():self.send_header(name,value)
                    self.end_headers();self.wfile.write(preview);return
                data=json.loads(body)
                if route=='/api/camera-login-check':
                    from camera_setup import check_camera_login
                    if data != {}:raise ValueError('camera_login_check_expects_empty_object')
                    if collector is None:self.reply({'error':'capture_client_unavailable'},503);return
                    result=check_camera_login(collector.camera)
                elif route=='/api/capture-continuation':
                    if collector is None:self.reply({'error':'continuation_capture_disabled'},409);return
                    result=collector.continue_after_gap(data)
                elif route=='/api/capture-trial':
                    if trial is None:self.reply({'error':'trial_unavailable'},503);return
                    if not isinstance(data,dict):raise ValueError('trial_action_invalid')
                    if set(data)=={'action','request_id','max_attempts','duration_seconds','interval_seconds'} and data['action']=='start':
                        result=trial.start(data['request_id'],data['max_attempts'],data['duration_seconds'],data['interval_seconds'])
                    elif set(data)=={'action','request_id'} and data['action']=='cancel':result=trial.cancel(data['request_id'])
                    else:raise ValueError('trial_action_invalid')
                elif route=='/api/setup/meter':
                    if not isinstance(data,dict) or set(data)!={'profile','revision'}:raise ValueError('meter_profile_invalid')
                    result=setup.meter.save(data['profile'],data['revision'])
                elif route=='/api/retention':
                    if retention is None:self.reply({'error':'retention_unavailable'},503);return
                    if not isinstance(data,dict) or set(data)!={'config','revision'}:raise ValueError('retention_settings_invalid')
                    result=retention.save_settings(data['config'],data['revision'])
                elif route=='/api/archive':
                    if archive is None:self.reply({'error':'archive_unavailable'},503);return
                    if not isinstance(data,dict):raise ValueError('archive_action_invalid')
                    if set(data)=={'action','config','revision'} and data['action']=='save':result=archive.save(data['config'],data['revision'])
                    elif set(data)=={'action','revision'} and data['action']=='retry':result=archive.retry(data['revision'])
                    else:raise ValueError('archive_action_invalid')
                elif route=='/api/camera-setup':
                    if camera_setup is None:self.reply({'error':'camera_not_configured'},503);return
                    action=data.get('action') if isinstance(data,dict) else None
                    if not isinstance(action,str):raise ValueError('invalid_camera_setup_action')
                    expected={'lighting-apply':{'action','revision','lighting'},'image-apply':{'action','revision','controls'},
                              'auto-mode':{'action','automatic'},'auto-picture':{'action','revision','orientation'},
                              'auto-recover':{'action','revision'}}.get(action,{'action'})
                    if not isinstance(data,dict) or set(data) != expected:raise ValueError('invalid_camera_setup_action')
                    result=camera_setup.start(data['action'],data.get('revision'),data.get('lighting'),data.get('controls'),
                                             data.get('automatic'),data.get('orientation'))
                elif route=='/api/setup/suggest-markers':
                    from marker_suggestions import propose
                    result=propose(setup.reference(data['reference_sha256']),data['crops'],setup.edits.current(data['reference_sha256']))
                elif route=='/api/reviews':
                    if reviews is None:self.reply({'error':'Image review storage is unavailable.'},503);return
                    result=reviews.save(data)
                elif route=='/api/reading-format':
                    if reading_format is None:self.reply({'error':'Reading format is not configured.'},503);return
                    result=reading_format.save(data['format'],data['revision'])
                else:
                    result=setup.save(data['reference_sha256'],data['design'],data['revision'])
                    image=getattr(camera_setup,'image_controls',None)
                    if image:image.calibration_saved(result['calibration']['reference_sha256'])
                self.reply(result)
            except ReviewConflict as exc:self.reply({'error':str(exc),'code':'review_conflict'},409)
            except ArchiveConflict as exc:self.reply({'error':str(exc),'code':'archive_conflict'},409)
            except FileNotFoundError:self.reply({'error':'Capture not found.'},404)
            except sqlite3.Error:self.reply({'error':'Review storage is unavailable. Reload before retrying.'},503)
            except RecursionError:self.reply({'error':'Setup document is too deeply nested.'},400)
            except (ValueError,KeyError,TypeError) as exc:self.reply({'error':str(exc)},400)
            except OSError:self.reply({'error':'Could not complete setup storage. Reload before retrying.'},503)
        def do_GET(self):
            try:self.read_request()
            except (BrokenPipeError,ConnectionResetError):pass
            except (OSError,sqlite3.Error):self.reply({'error':'Local storage is unavailable. Saved readings have not been replaced.','code':'storage_unavailable'},503)
        def read_request(self):
            if not self.allowed():self.send_error(403);return
            route=urllib.parse.urlsplit(self.path).path
            if route=='/api/capture-continuation':
                if collector is None:self.reply({'error':'continuation_capture_disabled'},409);return
                try:
                    query=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query,keep_blank_values=True,max_num_fields=1)
                    if query:
                        if set(query)!={'attempt_id'} or len(query['attempt_id'])!=1:raise ValueError('continuation_query_invalid')
                        from capture_recovery import continuation_record
                        with store.lock,store.connect() as db:
                            db.execute('BEGIN');record=continuation_record(db,query['attempt_id'][0])
                        self.reply(record)
                    else:self.reply(collector.continuation_review())
                except ValueError as exc:self.reply({'error':str(exc)},409)
                return
            if route=='/api/diagnostics':
                from diagnostics import build
                body=json.dumps(build(store,collector,recognition,setup,reading_format,mqtt_output,configuration,consumption,archive),indent=2,allow_nan=False).encode()
                self.send_response(200);self.send_header('Content-Type','application/json');self.send_header('Cache-Control','no-store');self.send_header('Content-Disposition','attachment; filename="aiedge-diagnostics.json"');self.send_header('Content-Length',str(len(body)));self.end_headers();self.wfile.write(body);return
            if store is None and (route.startswith('/api/') or route.startswith('/image/') or route.startswith('/compact-preview/') or route.startswith('/reference/')):
                self.reply({'error':'App storage could not be opened. Capture and MQTT are stopped. Check the data volume or restore a backup, then restart AIEdge.','code':'storage_startup_failed'},503);return
            if route=='/api/capture-trial/results':
                from trial_results import build
                try:
                    query=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query,keep_blank_values=True,max_num_fields=1)
                    if set(query)!={'request_id'} or len(query['request_id'])!=1:raise ValueError('trial_request_id_invalid')
                    result=build(trial,recognition,query['request_id'][0])
                except (ValueError,TypeError,RecursionError):
                    self.reply({'error':'trial_results_invalid'},400);return
                self.reply(result);return
            if route=='/api/capture-trial':
                query=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query,keep_blank_values=True)
                if set(query)-{'request_id'} or ('request_id' in query and len(query['request_id'])!=1):
                    self.reply({'error':'trial_request_id_invalid'},400);return
                try:
                    result=trial.status(query.get('request_id',[None])[0]) if trial else {'state':'unavailable','training_allowed':False,'accuracy_verified':False}
                except ValueError:
                    self.reply({'error':'trial_request_id_invalid'},400);return
                result.update(trial.availability() if trial else {'can_start':False,'block_reason':'trial_unavailable'})
                self.reply(result);return
            if route=='/api/chart-tail':
                from zoneinfo import ZoneInfo
                try:
                    query=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query,keep_blank_values=True,max_num_fields=1)
                    if set(query)!={'end'} or len(query['end'])!=1:raise ValueError()
                    end=int(query['end'][0])
                except ValueError:
                    self.reply({'error':'invalid_chart_time'},400);return
                usage=chart_usage(end) or (mqtt_output.status().get('usage',{}) if mqtt_output else {})
                state=usage.get('absolute_nominal') or {}
                zone=(usage.get('daily_nominal') or {}).get('timezone')
                if (not state or not zone or not chart_hours or not chart_hours.ledger or not reading_format
                        or millis(capture_time.fromisoformat(state['measured_at']))!=end):
                    self.reply({});return
                local=capture_time.fromtimestamp(end/1000,ZoneInfo(zone))
                start=millis(local.replace(minute=local.minute//10*10,second=0,microsecond=0))
                policy=getattr(getattr(mqtt_output,'daily',None),'evidence_policy',{}) or {}
                proof=chart_hours.ledger.live_tail(start,end,state,reading_format.status()['format'],policy)
                self.reply(dict(start=start,end=end,event=state['event_id'],digest=state['source_sha256'],proof=proof));return
            if route=='/api/register-history':
                from datetime import date
                from http.client import HTTPException
                from register_history import snapshot as register_snapshot
                try:
                    query=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query,keep_blank_values=True,max_num_fields=2)
                    if set(query)-{'days','end'} or query.get('days') not in (['7'],['28'],['91']):
                        raise ValueError()
                    until=date.fromisoformat(query['end'][0]) if 'end' in query else None
                    if until and (until.year<1971 or until.year>9998 or query['end']!=[until.isoformat()]):
                        raise ValueError()
                except (ValueError,OverflowError):
                    self.reply({'error':'invalid_history_period'},400);return
                if not chart_hours or not mqtt_output:
                    self.reply({'error':'register_history_unavailable'},503);return
                try:
                    result=register_snapshot(chart_hours.meter,mqtt_output.status(),int(query['days'][0]),until)
                except (ValueError,TypeError,KeyError,OSError,HTTPException,OverflowError):
                    self.reply({'error':'register_history_unavailable'},503);return
                self.reply(result);return
            if route in ('/api/chart-hours','/api/chart-window'):
                from datetime import datetime, timezone
                from http.client import HTTPException
                from zoneinfo import ZoneInfoNotFoundError
                try:
                    query=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query,max_num_fields=2,keep_blank_values=True)
                    staged=route=='/api/chart-window'
                    permitted = {'end','window'} if staged else {'end','minutes','prepared'}
                    if set(query)-permitted or len(query.get('end',[]))!=1:raise ValueError()
                    if 'prepared' in query and query['prepared']!=['1']:raise ValueError()
                    if staged and query.get('window') not in (['1'],['6'],['12'],['24'],['today']):raise ValueError()
                    interval=query.get('minutes',['60'])
                    if interval not in (['10'],['60']):raise ValueError()
                    end=int(query['end'][0])
                    now=int(datetime.now(timezone.utc).timestamp()*1000)
                    # Bound each request by its chart window. Recorder and the
                    # ledger determine whether a particular past date has data.
                    if not 3*86400000<=end<=now+60000:raise ValueError()
                except (KeyError,TypeError,ValueError):
                    self.reply({'error':'invalid_chart_time'},400);return
                try:
                    mqtt=mqtt_output.status() if mqtt_output else {}
                    usage=chart_usage(end) or mqtt.get('usage',{})
                    state=usage.get('daily_nominal') or {}
                    zone=state.get('timezone') or mqtt.get('overview_timezone')
                    policy=getattr(getattr(mqtt_output,'daily',None),'evidence_policy',{}) or {}
                    document=reading_format.status()['format'] if reading_format else None
                    if not zone or not chart_hours:
                        result={}
                    elif staged:
                        result=chart_hours.published_window(end,zone,query['window'][0],usage,document,policy)
                    elif 'prepared' in query:
                        result=chart_hours.prepared(end,zone,usage,document,policy)
                    else:
                        result=chart_hours.snapshot(end,zone,usage,document,policy,minutes=int(interval[0]),
                                                    profile=interval==['60'])
                except (ValueError,TypeError,KeyError,OSError,HTTPException,sqlite3.Error,ZoneInfoNotFoundError):
                    self.reply({'error':'chart_history_unavailable'},503);return
                self.reply(result);return
            if route=='/api/gas-periods':
                usage=mqtt_output.status().get('usage',{}) if mqtt_output and gas_periods else {}
                self.reply(gas_periods.snapshot(usage.get('recent'),usage.get('chart_period_reference') or usage.get('daily')) if usage else {'status':'no_source'})
                return
            if route=='/api/tracked-bounds':
                try:
                    usage = mqtt_output.status().get('usage', {}) if mqtt_output and reading_format else {}
                    query=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query,max_num_fields=1)
                    if 'end' in query:
                        usage=chart_usage(int(query['end'][0])) or usage
                    policy = getattr(getattr(mqtt_output, 'daily', None), 'evidence_policy', {}) or {}
                    data = tracked.snapshot(usage, reading_format.status()['format'], policy) if usage else {}
                except (ValueError, KeyError, TypeError, ArithmeticError, sqlite3.Error):
                    data = {}
                self.reply(data)
                return
            if route=='/api/gas-trend':
                usage=mqtt_output.status().get('usage',{}) if mqtt_output and gas_trend else {}
                self.reply(gas_trend.snapshot(usage.get('daily') or usage.get('chart_daily'),usage.get('movement_history')) if usage else {'status':'no_source'})
                return
            if route=='/api/overview':
                # The gas cards use broker-acknowledged values already in memory.
                # Keep ledger scans, recognition and recovery checks off this path.
                mqtt=mqtt_output.status() if mqtt_output else {'state':'disabled','error':None}
                remember_chart(mqtt)
                last_error=collector.last_error if collector else None
                self.reply({'mqtt':mqtt,'capture_error':last_error.get('error') if last_error else None})
                return
            if route=='/api/status':
                state=store.status();state.update(capture_enabled=collector is not None,missed_slots=collector.missed_slots if collector else 0)
                state['configuration']=configuration or {'state':'ready'}
                state['camera']=dict(collector.camera_state) if collector else {'state':'not_checked'}
                state['last_failure']=state['last_error']
                state['last_error']=collector.last_error if collector else None
                state['capture_recovery']=collector.recovery_status() if collector else {'state':'disabled'}
                if 'schedule' in state['capture_recovery']:
                    state['missed_slots']=state['capture_recovery']['schedule']['missed_nominal_slots']
                state['interval_seconds']=collector.interval if collector else None
                state['recognition']=recognition.latest() if recognition else {'state':'not_configured'}
                state['reading']=reading_format.evaluate(state['recognition']) if reading_format else {'state':'not_configured','value':None}
                state['setup_recovery']=setup.status().get('recovery') if setup else None
                state['format_recovery']=reading_format.status().get('recovery') if reading_format else None
                state['recognition_error']=recognition.last_error if recognition else None
                from ha_event_selection import status as selection_status
                state['event_selection']=selection_status(recognition)
                state['mqtt']=mqtt_output.status() if mqtt_output else {'state':'disabled','error':None}
                state['consumption']=consumption.status() if consumption else {'state':'unavailable' if consumption_error else 'not_configured','reason':consumption_error,'value':None,'accuracy_verified':False,'training_allowed':False}
                from reading_format import reconcile_reading
                state['reading']=reconcile_reading(state['reading'],state['consumption'])
                body=json.dumps(state).encode();kind='application/json'
            elif route=='/api/retention':
                try:state=retention.settings() if retention else {'error':'retention_unavailable'}
                except (ValueError,UnicodeError):self.reply({'error':'retention_settings_invalid'},503);return
                self.reply(state,200 if retention else 503);return
            elif route=='/api/archive':
                state=archive.status() if archive else {'state':'unavailable','error':'archive_unavailable'}
                body=json.dumps(state).encode();kind='application/json'
            elif route=='/api/camera-setup':
                state=camera_setup.status() if camera_setup else {'configured':False,'state':'idle','camera_settings_supported':False}
                body=json.dumps(state).encode();kind='application/json'
            elif route=='/api/reading-format':
                state=reading_format.status() if reading_format else {'revision':None,'format':None}
                if recognition:
                    with recognition.lock:
                        reader=recognition.reader
                        state.update(pipeline_id=reader.pipeline_id if reader else None,dials=[{'index':i,'name':d['name'],'direction':d['direction']} for i,d in enumerate(reader.dials)] if reader else [])
                body=json.dumps(state).encode();kind='application/json'
            elif route=='/api/setup':
                state=setup.status() if setup else {'revision':None,'calibration':None}
                if getattr(mqtt_output,'output_mode',None)=='gas_consumption':
                    state['configured_meter_type']='gas'
                state.update(available=setup is not None,token=token);body=json.dumps(state).encode();kind='application/json'
            elif route in ('/app.css','/parity.css'):
                body=(Path(__file__).parent/route[1:]).read_bytes();kind='text/css; charset=utf-8'
            elif route=='/favicon.svg':
                body=(Path(__file__).parent/'favicon.svg').read_bytes();kind='image/svg+xml'
            elif route in ('/register-history.js','/gas-charts.js','/event-selection-ui.js','/capture-trial.js','/notices.js','/setup.js','/meter-profile.js','/reading-format.js','/dashboard.js','/editor-geometry.js','/image-editor.js','/reference-image.js','/capture-review.js','/setup-flow.js','/camera-lighting.js','/camera-image.js','/archive.js','/integration.js'):
                body=(Path(__file__).parent/route[1:]).read_bytes();kind='text/javascript; charset=utf-8'
            elif route.startswith('/reference/') and setup:
                try:body=setup.reference(route.removeprefix('/reference/'));kind='image/png' if body.startswith(b'\x89PNG') else 'image/jpeg'
                except (ValueError,FileNotFoundError):self.send_error(404);return
            elif route.startswith('/api/reviews/'):
                if reviews is None:self.reply({'error':'Image review storage is unavailable.'},503);return
                try:result=reviews.get(int(route.removeprefix('/api/reviews/')))
                except FileNotFoundError:self.reply({'error':'Capture not found.'},404);return
                except (ValueError,TypeError) as exc:self.reply({'error':str(exc)},400);return
                body=json.dumps(result,allow_nan=False).encode();kind='application/json'
            elif route=='/api/capture-history':
                try:
                    query=urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query,keep_blank_values=True,max_num_fields=2)
                    if set(query)-{'before','limit'} or any(len(values)!=1 for values in query.values()):raise ValueError()
                    before=int(query['before'][0]) if 'before' in query else None
                    limit=int(query['limit'][0]) if 'limit' in query else 50
                    page=store.history(before,limit)
                    if reviews:reviews.summaries(page['items'])
                except ValueError:self.reply({'error':'Invalid capture history page.'},400);return
                body=json.dumps(page).encode();kind='application/json'
            elif route=='/api/captures':body=json.dumps(store.recent()).encode();kind='application/json'
            elif route.startswith('/compact-preview/'):
                from compact_capture import preview
                try:body=preview(store,route.removeprefix('/compact-preview/'));kind='image/png'
                except (ValueError,OSError,sqlite3.Error):self.send_error(404);return
            elif route.startswith('/image/'):
                try:body=store.image(route.removeprefix('/image/'));kind='image/jpeg'
                except (ValueError,FileNotFoundError):self.send_error(404);return
            elif route=='/':
                from chart_hours import CHART_RELEASE
                page=(Path(__file__).parent/'index.html').read_bytes()
                body=page.replace(b'data-chart-release=""',f'data-chart-release="{CHART_RELEASE}"'.encode(),1)
                kind='text/html; charset=utf-8'
            else:self.send_error(404);return
            self.send_response(200);self.send_header('Content-Type',kind);self.send_header('Content-Length',str(len(body)));self.send_header('Cache-Control','no-store');self.send_header('X-Content-Type-Options','nosniff');self.end_headers();self.wfile.write(body)
    return Handler

def create_reader(library,models,profile=None,calibration_file=None):
    from reader import Reader
    if calibration_file:
        from calibration import load
        profile,_=load(calibration_file)
    return Reader(library,models,profile)

def run_service(stop_signals):
    parser=argparse.ArgumentParser();parser.add_argument('--data',default='./data');parser.add_argument('--bind',default='127.0.0.1');parser.add_argument('--port',type=int,default=8099);parser.add_argument('--ingress',action='store_true');parser.add_argument('--native-library');parser.add_argument('--accounting-library');parser.add_argument('--models');group=parser.add_mutually_exclusive_group();group.add_argument('--calibration-profile');group.add_argument('--calibration-file')
    parser.add_argument('--event-selection-config',help='Explicit development opt-in; never enables capture or publication.')
    parser.add_argument('--supervised-data',action='store_true',help='Use Supervisor backup and restore layout.')
    args=parser.parse_args()
    options,configuration=load_options(args.data)
    if args.supervised_data:
        from hot_backup import startup
        args.data=str(startup(Path(args.data).absolute()))
    stop_signals.checkpoint()
    interval, options = split_capture_schedule(options)
    enabled = options['capture_enabled']
    storage_error=False
    try:store=Store(args.data)
    except (OSError,sqlite3.Error):
        store=None;storage_error=True;enabled=False
    stop_signals.checkpoint()
    collector=None;recognition=None;setup=None;reading_format=None;mqtt_output=None
    if not storage_error and any((args.native_library,args.models,(args.calibration_profile or args.calibration_file))):
        if not all((args.native_library,args.models)):raise ValueError('recognition_requires_library_and_models')
        from recognition import Recognition
        initial=create_reader(args.native_library,args.models,args.calibration_profile,args.calibration_file) if (args.calibration_profile or args.calibration_file) else None
        stop_signals.checkpoint()
        try:
            recognition=Recognition(store,initial)
            from setup_store import Setup
            if initial and (Path(args.data)/'calibration.json').exists():raise ValueError('explicit_profile_conflicts_with_saved_setup')
            def configured_reader(document):
                # Storage validation and the recovery UI do not need inference.
                from reader import Reader
                return Reader(args.native_library,args.models,document)
            setup=Setup(args.data,configured_reader,recognition)
            stop_signals.checkpoint()
            from reading_format import FormatStore
            reading_format=FormatStore(args.data,recognition,setup.meter)
        except (OSError,sqlite3.Error):
            recognition=None;setup=None;reading_format=None;enabled=False
            configuration={'state':'invalid','code':'setup_storage_unavailable'}
    selection_error=configuration.get('code')=='options_event_policy_invalid'
    if selection_error and recognition:
        recognition.ha_selection={'requested_mode':'EVENT_LAST_TWO','effective_mode':'BLOCKED','partial_supported':False,'failure':'options_event_policy_invalid','cadence_execution':'fixed','alignment_required':True}
    if args.event_selection_config or options.get('recognition_mode')=='EVENT_LAST_TWO':
        try:
            if args.event_selection_config:
                if options.get('recognition_mode')=='EVENT_LAST_TWO':raise ValueError('event_selection_authority_conflict')
                from event_selection_config import configure
                selected=configure(args.event_selection_config,store,recognition,reading_format,args.accounting_library)
            else:
                from ha_event_selection import configure
                selected=configure(options,store,recognition,reading_format,args.accounting_library)
                selected.ha_selection['fixed_interval_seconds'] = interval
            recognition=selected;setup.recognition=selected;reading_format.recognition=selected
        except (OSError,sqlite3.Error,ValueError,TypeError,UnicodeError,RecursionError):
            configuration={'state':'invalid','code':'event_selection_configuration_invalid'};enabled=False;selection_error=True
            if recognition:recognition.ha_selection={'requested_mode':'EVENT_LAST_TWO','effective_mode':'BLOCKED','partial_supported':False,'failure':'event_selection_configuration_invalid','cadence_execution':'fixed','alignment_required':True}
    consumption=None;consumption_error=None
    if args.accounting_library and recognition and reading_format and not selection_error:
        try:
            from consumption import Consumption
            consumption=Consumption(store,recognition,reading_format,args.accounting_library)
        except (OSError,sqlite3.Error,ValueError):
            consumption_error='consumption_runtime_unavailable'
            if args.event_selection_config or options.get('recognition_mode')=='EVENT_LAST_TWO':
                configuration={'state':'invalid','code':'event_selection_accounting_unavailable'};enabled=False;selection_error=True
    mqtt_enabled=options.get('mqtt_enabled',False) and not storage_error and configuration.get('state')=='ready'
    if mqtt_enabled and (recognition is None or reading_format is None):
        configuration={'state':'invalid','code':'options_mqtt_runtime_required'}
        mqtt_enabled=False;enabled=False
    retention_reader=None
    if setup and reading_format:
        from photo_register import PhotoRegister
        retention_reader=PhotoRegister(store,setup)
    photo_register=retention_reader if options.get('mqtt_output_mode')=='gas_consumption' else None
    if mqtt_enabled:
        from daily_mqtt import DailyPublisher
        from mqtt_output import MqttOutput
        def publication_snapshot():return mqtt_publication_state(store,recognition,reading_format,consumption,photo_register)
        try:
            daily = DailyPublisher(store, options.get('daily_evidence_policy'),
                                   checkpoint=Path(args.data) / 'daily-supported-source.json')
            mqtt_output=MqttOutput(args.data,publication_snapshot,interval,daily=daily,performance=store.performance,output_mode=options.get('mqtt_output_mode','reading'))
            if photo_register and hasattr(recognition, 'observation_context'):
                from original_meter import OriginalMeter
                mqtt_output.gas_sensors.absolute.originals = OriginalMeter(store, recognition, photo_register)
                if mqtt_output.output_mode == 'gas_consumption':
                    from observed_gas import ObservedGas
                    mqtt_output.observed_gas = ObservedGas(mqtt_output.gas_sensors.absolute.originals,
                                                           mqtt_output.gas_sensors.checkpoint)
        except (OSError,ValueError,UnicodeError):
            configuration={'state':'invalid','code':'mqtt_identity_unavailable'};enabled=False
    camera=None
    if store and configuration.get('state')=='ready' and options.get('camera_url'):
        camera=Camera(options['camera_url'],options.get('camera_token',''),options.get('camera_username',''),options.get('camera_password',''),performance=store.performance)
    if enabled:
        collector=Collector(store,camera,interval,recovery_floor=getattr(recognition,'observation_first_event',1))
        if args.supervised_data:
            from hot_backup import WORK
            collector.backup_work=Path(args.data).parent/WORK
    if enabled and hasattr(recognition,'observation_context'):
        from compact_capture import CompactCapture
        collector.compact=CompactCapture(store,camera,recognition)
    reviews=None
    if store:
        from review_store import Reviews
        try:reviews=Reviews(store,recognition)
        except (OSError,sqlite3.Error):pass
    archive=None
    if store:
        from archive import Archive
        try:archive=Archive(store)
        except (OSError,sqlite3.Error,ValueError):pass
    from camera_setup import CameraSetup
    from camera_lighting import CameraLighting
    from camera_image import CameraImage
    from camera_auto import CameraAuto
    lighting=CameraLighting(camera,args.data) if camera else None
    image_controls=CameraImage(camera,args.data) if camera else None
    auto_control=CameraAuto(camera,args.data,lighting,image_controls) if camera else None
    if camera:camera.lighting=lighting;camera.image_controls=image_controls;camera.auto_control=auto_control
    if image_controls and setup:
        saved=setup.status().get('calibration')
        if saved:image_controls.calibration_saved(saved.get('reference_sha256'))
    if collector and setup and reading_format and recognition:
        def continuation_context():
            return capture_context(options,args.data,setup,recognition,reading_format,collector.recovery_floor)
        collector.continuation_context=continuation_context
        collector.recover_interrupted_startup()
    preview=CameraSetup(camera,setup,interval,enabled,lighting,image_controls,auto_control) if store and configuration.get('state')=='ready' else None
    trial=None
    if store and camera and setup and recognition and reading_format:
        from capture_trial import CaptureTrial
        def trial_allowed():
            if enabled or mqtt_enabled or configuration.get('state')!='ready':return False
            if archive is None or archive.status()['config']['enabled']:return False
            saved=reading_format.status()['format']
            return bool(saved and recognition.reader and saved['pipeline_id']==recognition.reader.pipeline_id)
        def trial_context():
            return capture_trial_context(setup,recognition,reading_format)
        try:trial=CaptureTrial(store,camera,trial_allowed,context=trial_context)
        except (OSError,sqlite3.Error):pass
    stop_signals.checkpoint()
    from image_retention import ImageRetention
    retention = ImageRetention(store,archive,consumption,retention_reader,reading_format) if store and archive and reviews else None
    from gas_trend import GasTrend
    from gas_periods import GasPeriods
    from meter_history import frame_ids
    from chart_coverage import read_coverage
    trend=GasTrend(options['daily_history_entity'],meter_entity=options['meter_history_entity'],
                   lookup=lambda camera,ids: frame_ids(store,camera,ids),
                   coverage=lambda daily,track,cache: read_coverage(store,daily,track,cache)) if mqtt_output and options['mqtt_output_mode']=='gas_consumption' else None
    periods=GasPeriods(options['recent_history_entity']) if trend else None
    from chart_hours import BackgroundCharts, ChartHours, ledger_breaks
    from hourly_dial import LedgerHours
    hours=ChartHours(options['meter_history_entity'],options['nominal_history_entity'],
                     breaks=lambda start,end:ledger_breaks(store,start,end),ledger=LedgerHours(store,photo_register,recognition)) if trend else None
    prepared = BackgroundCharts(hours,mqtt_output,reading_format,Path(args.data)/'chart-history-v1.json') if hours else None
    if prepared:
        mqtt_output.chart_published = prepared.published
    server=AppHTTPServer((args.bind,args.port),handler(store,args.ingress,collector,recognition,setup,reading_format,mqtt_output,configuration,consumption,consumption_error,reviews,preview,archive,trial,retention,trend,periods,hours))
    from lifecycle import ServiceRuntime
    if not ServiceRuntime(server,(collector,recognition if not selection_error else None,mqtt_output,consumption,preview,archive if not selection_error else None,trial,retention if enabled and collector else None,prepared),signals=stop_signals).run():
        raise SystemExit('App request or worker shutdown timed out.')
def main():
    from lifecycle import StartupSignals,StartupStopped,lifecycle_event
    with StartupSignals() as stop_signals:
        try:run_service(stop_signals)
        except StartupStopped:lifecycle_event('aiedge_stopped',phase='startup',workers=0)
if __name__=='__main__':main()

