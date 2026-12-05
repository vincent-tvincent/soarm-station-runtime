import asyncio
from array import array
import copy
import json
import inspect
import os
import ssl
import threading
import time
import uuid
from pathlib import Path
from aiohttp import web
from rclpy.action import ActionClient
from rclpy.callback_groups import ReentrantCallbackGroup
from rosidl_runtime_py.convert import message_to_ordereddict
from rosidl_runtime_py.set_message import set_message_fields
from sensor_msgs.msg import JointState,CompressedImage
from diagnostic_msgs.msg import DiagnosticArray
from soarm_station_interfaces.msg import OperationStatus,OperationInput,Event,UploadStatus,WorkflowStatus,WorkflowDecision
from soarm_station_interfaces.msg import ObservationCameraFrame, ObservationSnapshot, SynchronizedCameraFrames
from soarm_station_interfaces.srv import SetControlPermission,SetTorque,Hold,QueryHistory
from soarm_station_interfaces.action import ExecuteOperation,ExecuteWorkflow
from .conversion import goal_from_dict,stream_from_dict
from .common import BaseNode,STATE,SENSOR,run,topic,stamp_ns
from soarm_station.dashboard_data import resources,render_motors,validate_motor_record
from soarm_station.graph_observer import GraphObserver
from soarm_station.observation_snapshot import ObservationBuffer
from soarm_station.observation_http import observation_response, synchronized_camera_response
from soarm_station.camera_set_cache import LatestCameraSet
from soarm_station.rpc_trace import RpcTraceClient,rpc_trace_socket
from soarm_station.subscription_activity import SubscriptionActivity,observe_subscription
from soarm_station.hold_receipts import ScopedHoldHistory
from soarm_station.web_access import dashboard_access_middleware
from soarm_station.web_streams import fixed_preview, requested_preview_size, stream_camera_frames
from soarm_station.manual_http import ManualRoutes
from soarm_station.leader_gateway import LeaderHostRegistry,native_start_state
from soarm_station.policy_manager import PolicyManager
from soarm_station.policy_http import mount_policy_routes
from soarm_station.ipc import Client
from soarm_station.policy_common import PolicyError
from soarm_station.readiness import project_readiness
from soarm_station.http_operations import OperationRequests,RequestConflict
from soarm_station.browser_leader_profiles import mount_browser_leader_routes

ASSET_NAMES=frozenset(('app.js','graph.js','transport.js','styles.css','camera-layout.js','camera-mapping.js','payload-model.js','manual-panel.js','browser-leader-panel.js','leader-serial.js','gamepad-panel.js','gamepad-input.js','fk-view.js','policy-management.js','policy-management.css','policy-draft.js','policy-api.js','yaml-vendor.js','LICENSE-yaml.txt'))

# Only these browser-reported labels may be written to the station journal.
CONTROL_STOP_REASONS = frozenset({
    'operator_hold', 'control_hidden', 'tab_hidden', 'page_exit', 'browser_leader_stop',
    'client_disconnect', 'operation_retired', 'operation_result', 'client_retired',
    'client_error', 'leader_sample_error',
})

def asdict(m):return dict(message_to_ordereddict(m))
def telemetry_view(config,upload):
    """Describe local durable history without opening SQLite or exposing paths."""
    monitoring=config.get('monitoring',{})
    remote=bool(config.get('collector',{}).get('url'))
    storage_bytes=None
    database=config.get('database')
    if database:
        try:
            storage_bytes=Path(database).stat().st_size
            for suffix in ('-wal','-shm'):
                try:storage_bytes+=Path(str(database)+suffix).stat().st_size
                except FileNotFoundError:pass
        except OSError:storage_bytes=None
    value={**upload,'delivery_mode':'remote' if remote else 'local',
        'sample_period_s':monitoring.get('period_s',10),
        'retention_days':monitoring.get('retention_days',30),
        'storage_limit_mb':monitoring.get('storage_limit_mb',512),'storage_bytes':storage_bytes}
    if not remote:
        value['queued']=0
        if value.get('error')=='Collector endpoint not configured':value['error']=''
    return value
async def resolved(f,timeout=5):
    deadline=time.monotonic()+timeout
    while not f.done():
        if time.monotonic()>deadline:raise TimeoutError('ROS response timed out')
        await asyncio.sleep(.005)
    return f.result()

async def snapshot_response(snapshot):
    body = await asyncio.to_thread(lambda: json.dumps(snapshot(), separators=(',', ':')))
    response = web.Response(text=body, content_type='application/json', zlib_executor_size=8192,
                            headers={'Cache-Control':'no-store', 'Vary':'Accept-Encoding'})
    response.enable_compression()
    return response


async def bind_control_owner(socket_path,binding):
    """Keep an operation-scoped native connection alive for the WebSocket.

    Closing this connection (including process death) is an event-based hold.
    A canceled coroutine must also close a bind that finishes later in a worker.
    """
    client=Client(socket_path)
    pending=asyncio.create_task(asyncio.to_thread(client.call,'bind_control_owner',**binding))
    try:
        response=await asyncio.shield(pending)
        if response.get('accepted') is not True or any(response.get(key)!=binding[key]
                for key in ('arm_id','controller_session','operation_id')):
            raise ValueError('Native control owner binding was not confirmed')
        return client
    except BaseException:
        client.close()
        def close_late(future):
            try:future.result()
            except (Exception,asyncio.CancelledError):pass
            finally:client.close()
        pending.add_done_callback(close_late)
        raise

class DashboardNode(BaseNode):
    def __init__(self):
        super().__init__('dashboard_node');self.states={};self.inference={};self.joints={};self.images={};self.events=[];self.upload={};self.workflows={};self.decisions=[];self.goals={};self.stopping=False
        self.motor_records={};self.motor_record_errors={};self.public_resources=resources(self.config)
        self.scoped_holds = ScopedHoldHistory()
        self.camera_cutoffs={};self.component_diagnostics={};self.readiness_receipts={}
        self.policy_manager=PolicyManager(self.config,resources=lambda:self.public_resources,bridge=Client(self.config['socket']))
        self.subscription_activity=SubscriptionActivity()
        rpc_provider=RpcTraceClient(rpc_trace_socket(self.config)) if self.config.get('rpc_trace',{}).get('enabled',True) else None
        self.graph_observer=GraphObserver(self,self.config.get('graph_observer',{}),activity_provider=self.subscription_activity.snapshot,rpc_provider=rpc_provider)
        group=ReentrantCallbackGroup()
        self.permission_client=self.create_client(SetControlPermission,'/soarm_station/lerobot/set_permission',callback_group=group)
        self.hold_client=self.create_client(Hold,'/soarm_station/lerobot/hold',callback_group=group)
        self.torque_client=self.create_client(SetTorque,'/soarm_station/lerobot/set_torque',callback_group=group)
        self.history_client=self.create_client(QueryHistory,'/soarm_station/telemetry/query_history',callback_group=group)
        self.operation=ActionClient(self,ExecuteOperation,'/soarm_station/lerobot/operate',callback_group=group)
        self.workflow=ActionClient(self,ExecuteWorkflow,'/soarm_station/workflows/execute',callback_group=group)
        self.command=self.create_publisher(OperationInput,'/soarm_station/lerobot/command_stream',SENSOR)
        def subscribe(message_type,name,callback,qos):
            return observe_subscription(self.subscription_activity,self.create_subscription,message_type,name,callback,qos)
        camera_ids = [c['id'] for c in self.config['cameras']]
        self.camera_sets = LatestCameraSet(camera_ids, self.config.get('camera_sync', {}).get('max_skew_ms', 25))
        subscribe(SynchronizedCameraFrames, '/soarm_station/camera/synchronized', self.camera_sets.receive, SENSOR)
        self.observations = ObservationBuffer(camera_ids, [a['id'] for a in self.config['arms']])
        self.observation_pubs = {}
        for a in self.config['arms']:
            n=a['id']
            self.observation_pubs[n] = self.create_publisher(ObservationSnapshot, topic(n, 'observation'), SENSOR)
            subscribe(JointState,topic(n,'joint_states'),lambda m,n=n:self.receive_joints(n,m),SENSOR)
            subscribe(OperationStatus,topic(n,'lerobot/status'),lambda m,n=n:self.receive_state(n,m),STATE)
            subscribe(DiagnosticArray,topic(n,'lerobot/inference_status'),lambda m,n=n:self.inference.__setitem__(n,asdict(m)),STATE)
        for c in self.config['cameras']:
            subscribe(CompressedImage,'/soarm_station/camera/'+c['id']+'/image_raw/compressed',lambda m,n=c['id']:self.receive_image(n,m),SENSOR)
        subscribe(Event,'/soarm_station/events',self.event,STATE)
        subscribe(UploadStatus,'/soarm_station/telemetry/upload_status',lambda m:setattr(self,'upload',asdict(m)),STATE)
        subscribe(WorkflowDecision,'/soarm_station/workflow/decision',lambda m:self.decisions.append(asdict(m)) or self.decisions.__delitem__(slice(None,-50)),STATE)
        subscribe(WorkflowStatus,'/soarm_station/workflow/status',lambda m:self.workflows.__setitem__(m.arm_id,asdict(m)),STATE)
        subscribe(DiagnosticArray,'/soarm_station/health',self.motor_health,STATE)
        subscribe(DiagnosticArray,'/soarm_station/diagnostics',self.component_health,STATE)
        self.graph_observer.start()
        self.loop=asyncio.new_event_loop();self.thread=threading.Thread(target=self.serve,daemon=True);self.thread.start()
    def event(self,m):self.events.append(asdict(m));self.events=self.events[-100:]
    def receive_joints(self,name,message):
        self.joints[name] = asdict(message)
        stamp = message.header.stamp
        self.observations.add_joints(name, stamp.sec * 10**9 + stamp.nanosec, self.joints[name])
    def receive_state(self,name,message):
        self.states[name]=asdict(message)
        stamp = message.header.stamp
        self.observations.add_status(name, stamp.sec * 10**9 + stamp.nanosec, self.states[name])
        self.source_receipt('controller:'+name,message.header.stamp)
    def source_receipt(self,key,stamp):
        age=(time.time_ns()-(stamp.sec*10**9+stamp.nanosec))/1e9
        if age>=0:self.readiness_receipts[key]=time.monotonic()-age
        else:self.readiness_receipts.pop(key,None)
    def receive_image(self,name,message):
        stamp=message.header.stamp.sec*10**9+message.header.stamp.nanosec
        if stamp < self.camera_cutoffs.get(name, 0):return
        data = bytes(message.data)
        self.images[name] = (data, stamp)
        self.observations.add_camera(name, stamp, message.header.frame_id, data)
        # Readiness is about new source frames, not repeated cached publications.
        self.source_receipt('image:'+name,message.header.stamp)
    def component_health(self,message):
        expected={'camera:'+c['id'] for c in self.config['cameras']}|{'/soarm_station/telemetry_node/storage'}
        for status in message.status:
            if status.name not in expected:continue
            self.component_diagnostics[status.name]={'message':status.message,
                'values':{v.key:v.value for v in status.values}}
            self.source_receipt('diagnostic:'+status.name,message.header.stamp)
    def serve(self):
        asyncio.set_event_loop(self.loop)
        try:self.loop.run_until_complete(self.start_web());self.loop.run_forever()
        except Exception as exc:self.get_logger().error('Dashboard failed: '+str(exc))
        finally:
            if hasattr(self,'runner'):self.loop.run_until_complete(self.runner.cleanup())
            self.loop.close()
    async def start_web(self):
        cfg=self.config['web'];token=os.environ.get(cfg.get('token_env','SOARM_STATION_TOKEN'),'')
        app=self.create_app(token)
        self.runner=web.AppRunner(app,access_log=None);await self.runner.setup()
        context=ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        parent=Path(self.config['_path']).parent
        context.load_cert_chain(parent/cfg['cert'],parent/cfg['key'])
        await web.TCPSite(self.runner,cfg.get('host','0.0.0.0'),cfg.get('port',8443),ssl_context=context).start()
    def create_app(self,token=''):
        if not hasattr(self,'operation_requests'):self.operation_requests=OperationRequests()
        app=web.Application(middlewares=[dashboard_access_middleware(self.config.get('web',{}),token)],client_max_size=262144)
        app.router.add_get('/',self.index);app.router.add_get('/api/status',self.status);app.router.add_get('/api/history',self.history)
        app.router.add_get('/api/arms/{arm_id}/observation',self.observation,allow_head=False)
        app.router.add_get('/api/cameras/synchronized',self.synchronized_cameras,allow_head=False)
        app.router.add_post('/api/permission',self.permission);app.router.add_post('/api/hold',self.hold)
        app.router.add_post('/api/torque',self.torque)
        app.router.add_post('/api/stream',self.stream_input);app.router.add_post('/api/operate',self.operate);app.router.add_get('/api/operations/{id}',self.operation_status)
        app.router.add_post('/api/operations/{id}/cancel',self.cancel_operation)
        app.router.add_post('/api/workflows',self.start_workflow);app.router.add_get('/api/cameras/{id}.jpg',self.image)
        camera_ids = {c['id'] for c in self.config.get('cameras', [])}
        camera_peers = None
        async def camera_webrtc(request):
            nonlocal camera_peers
            camera_id = request.match_info['id']
            if camera_id not in camera_ids:
                raise web.HTTPNotFound(text='Unknown camera')
            if camera_peers is None:
                try:
                    from soarm_station.camera_webrtc import CameraPeers
                except ImportError as error:
                    raise web.HTTPServiceUnavailable(text='WebRTC media dependencies are unavailable') from error
                camera_peers = CameraPeers()
            result = await camera_peers.negotiate(await request.json(), lambda: self.images.get(camera_id))
            return web.json_response(result, headers={'Cache-Control':'no-store'})
        async def close_camera_peers(app):
            if camera_peers is not None:
                await camera_peers.close()
        app.router.add_post('/api/cameras/{id}/webrtc', camera_webrtc)
        app.on_shutdown.append(close_camera_peers)
        app.router.add_get('/ws/control',self.control);app.router.add_get('/ws/camera/{id}',self.camera_stream)
        app.router.add_get('/assets/{file}',self.asset)
        async def camera_mapping(request):
            change = None
            if request.method == 'POST':
                change = await request.json()
                if not isinstance(change, dict):
                    raise ValueError('Camera mapping change must be an object.')
            def query():
                client = Client(self.config['socket'])
                try:
                    return client.call('camera_mapping', change=change)
                finally:
                    client.close()
            try:
                result = await asyncio.to_thread(query)
            except PolicyError as exc:
                return web.Response(text=exc.message, status=exc.status)
            except (OSError, EOFError):
                raise web.HTTPServiceUnavailable(text='Camera owner is unavailable.')
            for role, cutoff in result.get('changed_at_ns', {}).items():
                if cutoff > self.camera_cutoffs.get(role, 0):
                    self.observations.clear_camera(role, cutoff)
                    self.camera_sets.clear_camera(role, cutoff)
                    self.camera_cutoffs[role] = cutoff
                # Keep any first frame that already arrived from the replacement.
                if self.images.get(role, (None, 0))[1] < cutoff:
                    self.images.pop(role, None)
                    self.readiness_receipts.pop('image:'+role, None)
            return web.json_response(result, headers={'Cache-Control':'no-store'})
        app.router.add_get('/api/camera-mapping', camera_mapping)
        app.router.add_post('/api/camera-mapping', camera_mapping)
        app.router.add_get('/api/resources',self.api_resources)
        app.router.add_get('/api/graph',self.graph_status);app.router.add_get('/api/v1/ros/graph',self.graph_status)
        app.router.add_post('/api/graph/sample',self.graph_sample);app.router.add_post('/api/v1/ros/sample',self.graph_sample)
        app.router.add_post('/api/v1/ros/watch',self.graph_watch)
        ManualRoutes(self.config, native_socket=self.config.get('socket'),
                     trajectory_states=lambda:dict(self.states)).mount(app)
        mount_browser_leader_routes(app,self.config,root=os.environ.get('SOARM_STATION_ROOT'))
        async def conditional_hold(arm,session,principal,operation_id=None):
            def call():
                client=Client(self.config['socket'])
                try:return client.call('hold_owned',arm_id=arm,controller_session=session,principal=principal,operation_id=operation_id)
                finally:client.close()
            return await asyncio.to_thread(call)
        async def leader_start_state():
            started=time.monotonic()
            def read():
                client=Client(self.config['socket'])
                try:return client.call('snapshot')
                finally:client.close()
            snapshot=await asyncio.to_thread(read)
            return native_start_state(snapshot,self.public_resources,(time.monotonic()-started)*1000)
        # Admission uses authoritative native state: the permission service may
        # reply before the ROS cache sees its next status publication. Cleanup
        # also verifies native hold completion and never queries the policy store.
        self.leader_registry=LeaderHostRegistry(lambda:{'arms':dict(self.states),'resources':self.public_resources},
            conditional_hold,start_state_provider=leader_start_state,
            cache_path=Path(self.config['_path']).parent/'input-hosts.json' if self.config.get('_path') else None)
        self.leader_registry.register_routes(app)
        if getattr(self,'policy_manager',None) is not None:
            mount_policy_routes(app,self.policy_manager)
            async def close_policy(app):await asyncio.to_thread(self.policy_manager.close)
            app.on_cleanup.append(close_policy)
        return app
    async def index(self,r):return web.Response(text=(Path(os.environ['SOARM_STATION_ROOT'])/'web/index.html').read_text(),content_type='text/html')
    def motor_health(self,message):
        self.component_health(message)
        expected={a['id']+'/motors':a for a in self.config['arms']}
        for status in message.status:
            arm=expected.get(status.name)
            if arm is None:continue
            try:
                values=[value.value for value in status.values if value.key=='status']
                if len(values)!=1 or len(values[0])>131072:raise ValueError('Invalid motor telemetry envelope')
                record=validate_motor_record(json.loads(values[0]),arm)
            except (ValueError,TypeError,OverflowError) as exc:
                self.motor_record_errors[arm['id']]='Rejected malformed motor telemetry: '+str(exc)[:128]
                continue
            self.motor_records[arm['id']]=record;self.motor_record_errors.pop(arm['id'],None)
    async def asset(self,request):
        name=request.match_info['file']
        if name not in ASSET_NAMES:raise web.HTTPNotFound()
        root=(Path(os.environ['SOARM_STATION_ROOT'])/'web').resolve();path=(root/name).resolve()
        if path.parent!=root or not path.is_file():raise web.HTTPNotFound()
        return web.FileResponse(path,headers={'Cache-Control':'no-cache'})
    def resource_view(self):
        value=copy.deepcopy(self.public_resources)
        if getattr(self,'policy_manager',None) is not None:
            prepared=self.policy_manager.public_runtime_profiles()
            prepared_ids={p['id'] for p in prepared}
            value['profiles']=[p for p in value['profiles'] if p['id'] not in prepared_ids]+prepared
            for arm in value['arms']:arm['profile_ids']=[p['id'] for p in value['profiles'] if p.get('arm_id')==arm['id']]
        return value
    async def api_resources(self,request):return web.json_response(await asyncio.to_thread(self.resource_view))
    async def graph_status(self,request):return await snapshot_response(self.graph_observer.snapshot)
    async def graph_sample(self,request):
        body=await request.json()
        if not isinstance(body,dict):raise ValueError('JSON object required')
        return web.json_response(self.graph_observer.sample(body))
    async def graph_watch(self,request):
        try:
            body=await request.json()
            if not isinstance(body,dict):raise ValueError('JSON object required')
            result=await asyncio.to_thread(self.graph_observer.watch,body)
        except (ValueError,KeyError) as exc:
            return web.json_response({'schema_version':1,'accepted':False,'reason':str(exc)},status=400)
        return web.json_response(result,headers={'Cache-Control':'no-store'})
    def state(self):
        arms = dict(self.states)
        if getattr(self, 'scoped_holds', None) is not None:
            arms = {arm: self.scoped_holds.for_status(state) for arm, state in arms.items()}
        return {'schema_version':1,'resources':self.resource_view(),
        'readiness':project_readiness(self.config,dict(self.states),dict(self.readiness_receipts),dict(self.component_diagnostics),
            self.leader_registry.snapshot()['hosts'] if hasattr(self,'leader_registry') else [],time.monotonic()),
        'motor_status':render_motors(self.config,dict(self.motor_records),dict(self.joints),dict(self.states),time.time_ns(),dict(self.motor_record_errors)),'device_id':self.config['device_id'],'arms':arms,'inference':dict(self.inference),'joints':dict(self.joints),'cameras':list(self.images),'upload':telemetry_view(self.config,self.upload),'events':list(self.events),'workflows':dict(self.workflows),'decisions':list(self.decisions)}
    async def status(self,r):return await snapshot_response(self.state)
    async def history(self,r):
        q=QueryHistory.Request();q.arm_id=r.query.get('arm','');q.after_sequence=int(r.query.get('after',0));q.page_size=min(500,int(r.query.get('limit',100)))
        value=asdict(await resolved(self.history_client.call_async(q)))
        return web.json_response(value,status=200 if value.get('available',True) else 503)
    async def permission(self,r):
        b=await r.json();q=SetControlPermission.Request();q.request_id=uuid.uuid4().hex;q.arm_id=b['arm_id'];q.operator_session_id=b.get('operator_session_id','browser')
        q.expected_controller_session=b['controller_session'];q.enable=bool(b['enable'])
        return web.json_response(asdict(await resolved(self.permission_client.call_async(q))))
    async def hold(self,r):
        b=await r.json()
        if not isinstance(b,dict) or not isinstance(b.get('arm_id'),str) or not b['arm_id']:
            raise ValueError('Explicit arm_id required')
        scope=('controller_session','operator_session_id','operation_id')
        if any(key in b for key in scope):
            if not all(key in b for key in scope):raise ValueError('Complete hold ownership scope required')
            if any(not isinstance(b[key],str) or not 1<=len(b[key])<=128 for key in scope[:2]):
                raise ValueError('Controller and operator sessions are required')
            operation=b['operation_id']
            if operation is not None and (not isinstance(operation,str) or not 1<=len(operation)<=128):
                raise ValueError('operation_id must identify the owned operation or be null before admission')
            result=self.leader_registry.hold_callback(b['arm_id'],b['controller_session'],b['operator_session_id'],operation)
            if inspect.isawaitable(result):result=await result
            response = result if isinstance(result,dict) else {'success':bool(result)}
            cause = b.get('client_stop_reason')
            known_cause = isinstance(cause, str) and cause in CONTROL_STOP_REASONS
            if getattr(self, 'scoped_holds', None) is not None:
                hint = cause if known_cause else ('unrecognized' if cause is not None else None)
                self.scoped_holds.remember(b, response, hint)
            if known_cause:
                self.get_logger().info('Control hold ' + json.dumps({
                    'arm': b['arm_id'][:64], 'operation': operation, 'browser_reason': cause,
                    'hold_acknowledged': bool(response.get('success'))}))
            return web.json_response(response)
        return web.json_response(asdict(await resolved(self.hold_client.call_async(Hold.Request(arm_id=b['arm_id'])))))
    async def torque(self,r):
        body=await r.json()
        if not isinstance(body,dict) or type(body.get('enabled')) is not bool:
            raise ValueError('Torque enabled must be boolean')
        for key in ('arm_id','controller_session'):
            if not isinstance(body.get(key),str) or not 1<=len(body[key])<=64:
                raise ValueError('Explicit bounded '+key+' required')
        request=SetTorque.Request(arm_id=body['arm_id'],expected_controller_session=body['controller_session'],enabled=body['enabled'])
        return web.json_response(asdict(await resolved(self.torque_client.call_async(request))))
    async def submit(self,b,principal,feedback=None,*,persistent_target=False):
        g=goal_from_dict(b,principal,persistent_target=persistent_target);latest={}
        def receive_feedback(m):
            latest.clear();latest.update(asdict(m.feedback.status))
            if feedback:feedback(m)
        pending_goal=self.operation.send_goal_async(g,feedback_callback=receive_feedback)
        try:h=await resolved(pending_goal)
        except BaseException:
            if persistent_target or b.get('source') == 'browser_leader':
                # A persistent target cannot rely on an idle timer to clean up
                # an accepted goal whose gateway response was lost/canceled.
                def retire_late(future):
                    try:late=future.result()
                    except (Exception,asyncio.CancelledError):return
                    if late is not None and late.accepted:late.cancel_goal_async()
                pending_goal.add_done_callback(retire_late)
            raise
        if not h.accepted:raise ValueError('Operation rejected')
        request_id=uuid.uuid4().hex;self.goals[request_id]={'handle':h,'future':h.get_result_async(),'feedback':latest}
        if len(self.goals)>128:
            for k in list(self.goals):
                if self.goals[k]['future'].done():self.goals.pop(k)
                if len(self.goals)<=128:break
        return request_id,h
    async def operate(self,r):
        body=await r.json()
        if not isinstance(body,dict):raise ValueError('JSON object required')
        body=dict(body);body.setdefault('request_id',uuid.uuid4().hex)
        principal=body.get('operator_session_id','browser')
        OperationRequests.identity(body['request_id'],principal)
        try:goal=goal_from_dict(body,principal)
        except (AssertionError,KeyError,TypeError,OverflowError) as error:
            raise ValueError('Invalid operation request: '+str(error)[:256]) from error
        def send(feedback):
            return self.operation.send_goal_async(goal,feedback_callback=lambda message:feedback(asdict(message.feedback.status)))
        try:identifier=self.operation_requests.register(body,principal,send,lambda message:asdict(message.result))
        except RequestConflict as error:raise web.HTTPConflict(text=str(error))
        except RuntimeError as error:raise web.HTTPServiceUnavailable(text=str(error))
        return web.json_response({'request_id':identifier})
    async def operation_status(self,r):
        identifier=r.match_info['id']
        if self.operation_requests.contains(identifier):return web.json_response(self.operation_requests.snapshot(identifier))
        if identifier not in self.goals:raise web.HTTPNotFound(text='Operation request is not known')
        g=self.goals[identifier];return web.json_response({'done':g['future'].done(),'result':asdict(g['future'].result().result) if g['future'].done() else None,'feedback':dict(g['feedback'])})
    async def cancel_operation(self,r):
        body=await r.json()
        if not isinstance(body,dict):raise ValueError('JSON object required')
        principal=body.get('operator_session_id')
        if not isinstance(principal,str) or not principal:raise ValueError('operator_session_id required')
        try:return web.json_response(self.operation_requests.cancel(r.match_info['id'],principal))
        except KeyError:raise web.HTTPNotFound(text='Operation request is not known')
        except PermissionError as error:raise web.HTTPForbidden(text=str(error))
        except RuntimeError as error:raise web.HTTPServiceUnavailable(text=str(error))
    async def stream_input(self,r):
        b=await r.json();self.command.publish(stream_from_dict(b,b['operator_session_id']));return web.json_response({'forwarded':True})
    async def start_workflow(self,r):
        b=await r.json();g=ExecuteWorkflow.Goal();g.context.schema_version=1;g.context.arm_id=b['arm_id'];g.context.operator_session_id=b.get('operator_session_id','browser');g.definition_id=b['definition_id']
        h=await resolved(self.workflow.send_goal_async(g));return web.json_response({'accepted':h.accepted})
    def prepare_observation_publication(self, arm_id, sample):
        publisher = self.observation_pubs[arm_id]
        if not publisher.get_subscription_count():
            return None
        msg = ObservationSnapshot()
        msg.schema_version = 1
        msg.arm_id = arm_id
        stamp_ns(msg.header.stamp, sample['stamp_ns'])
        msg.span_ns = sample['span_ns']
        set_message_fields(msg.joint_state, sample['joint_state'])
        set_message_fields(msg.arm_status, sample['arm_status'])
        for camera_id, frame in sample['cameras'].items():
            entry = ObservationCameraFrame()
            entry.camera_id = camera_id
            entry.image.format = 'jpeg'
            entry.image.header.frame_id = frame['frame_id']
            stamp_ns(entry.image.header.stamp, frame['stamp_ns'])
            entry.image.data = array('B', frame['jpeg'])
            msg.frames.append(entry)
        return lambda: publisher.publish(msg)

    async def observation(self, request):
        return await observation_response(request, self.observations, self.observation_pubs,
                                          bool(self.config['cameras']), self.prepare_observation_publication,
                                          getattr(self, 'scoped_holds', None))

    async def synchronized_cameras(self, request):
        return await synchronized_camera_response(request, self.camera_sets)

    async def image(self,r):
        role = r.match_info['id']
        size = requested_preview_size(r.query)
        frame = self.images.get(role)
        if frame is None:
            if size and any(c['id'] == role for c in self.config['cameras']):
                raise web.HTTPServiceUnavailable(text='Waiting for a camera frame', headers={'Cache-Control':'no-store'})
            raise web.HTTPNotFound()
        data, stamp = frame
        headers = {'X-Source-Time-Ns':str(stamp), 'Cache-Control':'no-store'}
        if size:
            def check_fresh():
                age_ns = time.time_ns() - stamp
                if not 0 <= age_ns <= 2_000_000_000 or stamp < self.camera_cutoffs.get(role, 0):
                    raise web.HTTPServiceUnavailable(text='Camera frame is stale', headers=headers)
            check_fresh()
            data = await asyncio.to_thread(fixed_preview, data, size) if data else None
            if data is None:
                raise web.HTTPServiceUnavailable(text='Camera preview could not be decoded', headers=headers)
            check_fresh()  # Resize could wait behind other readers or a remap.
        return web.Response(body=data, content_type='image/jpeg', headers=headers)
    async def camera_stream(self,r):
        n=r.match_info['id']
        return await stream_camera_frames(r,lambda:self.images.get(n),lambda:self.stopping)
    async def control(self,r):
        ws=web.WebSocketResponse(protocols=['soarm_station'],max_msg_size=262144,heartbeat=10,receive_timeout=2);await ws.prepare(r)
        arm='';h=None;feedback={};principal=uuid.uuid4().hex;control_owner=None
        started=time.monotonic()
        cause='socket_ended'
        peer_code=None
        browser_reason=None
        error_type=None
        last_forwarded=None
        try:
            b=await ws.receive_json(timeout=5);arm=b['arm_id']
            if b['operation_type']!='DIRECT' or b['mode']!='STREAM':raise ValueError('Remote control uses DIRECT STREAM')
            semantics=b.get('input_semantics','live_sample')
            if semantics not in ('live_sample','persistent_target'):
                raise ValueError('Unknown DIRECT input semantics')
            browser_leader = b.get('source') == 'browser_leader'
            if browser_leader and semantics != 'live_sample':
                raise ValueError('Browser leader input requires fresh live samples')
            bind_lifetime = browser_leader or semantics == 'persistent_target'
            state=self.states[arm]
            # Opening a socket is not consent to arm: permission must already be granted to this requested operator ID.
            principal=b['operator_session_id']
            def on_feedback(m):feedback.clear();feedback.update(asdict(m.feedback.status))
            # Sampled leader input and latched manual input both release their
            # exact operation on owner EOF. Only latched input retains a target.
            i,h=await self.submit(b,principal,on_feedback,persistent_target=semantics=='persistent_target');result=self.goals[i]['future'];last_feedback=0.;last_state=0.
            while not ws.closed and not self.stopping and not result.done():
                t=time.monotonic()
                if bind_lifetime and control_owner is None and feedback.get('operation_id'):
                    binding={
                        'arm_id':arm,'controller_session':b['controller_session'],
                        'principal':principal,'operation_id':feedback['operation_id']}
                    if browser_leader:binding['live_sample_owner']=True
                    control_owner=await bind_control_owner(self.config['socket'],binding)
                if feedback and (not bind_lifetime or control_owner is not None) and t-last_feedback>=.05:
                    await ws.send_json({'type':'grant','grant':dict(feedback)});last_feedback=t
                if t-last_state>=.01:
                    await ws.send_json({'type':'state','state':self.states.get(arm),'joints':self.joints.get(arm)});last_state=t
                try:m=await ws.receive(timeout=.005)
                except asyncio.TimeoutError:continue
                if m.type==web.WSMsgType.TEXT:
                    import math
                    d=None
                    try:
                        d=json.loads(m.data)
                        if not isinstance(d,dict):raise ValueError('Control frame must be a JSON object')
                        if d.get('arm_id')!=arm:raise ValueError('Arm mismatch')
                        if bind_lifetime and control_owner is None:
                            raise ValueError('Persistent control ownership is not ready' if not browser_leader else 'Leader control ownership is not ready')
                        for key in ('runtime_boot_id','controller_session','operation_id','window_id'):
                            if not isinstance(d.get(key),str) or not 1<=len(d[key])<=64:raise ValueError('Invalid '+key)
                        for key in ('operation_epoch','sequence'):
                            if type(d.get(key))!=int or not 0<=d[key]<2**64:raise ValueError('Invalid '+key)
                        if 'semantic_revision' in d and (type(d['semantic_revision'])!=int or not 0<=d['semantic_revision']<2**64):
                            raise ValueError('Invalid semantic_revision')
                        if d.get('frame_kind') not in ('COMMAND','HEARTBEAT','END'):raise ValueError('Unknown frame kind')
                        if d['frame_kind']=='COMMAND':
                            if not isinstance(d.get('input_id'),str) or not 1<=len(d['input_id'])<=64:raise ValueError('Input ID required')
                            kind=d.get('payload_kind','DIRECT_JOINT_TARGET')
                            if kind=='MANUAL_JOG':
                                if semantics!='persistent_target' or control_owner is None:
                                    raise ValueError('Jog requires an owned manual stream')
                                if not isinstance(d.get('body'),dict):
                                    raise ValueError('Manual jog body required')
                            elif kind=='DIRECT_JOINT_TARGET':
                                body=d.get('body');positions=body.get('positions') if isinstance(body,dict) else None
                                if not isinstance(positions,dict) or not 1<=len(positions)<=64:raise ValueError('Named joint target required')
                                if any(not isinstance(name,str) or not 1<=len(name)<=64 or type(value) not in (int,float) or not math.isfinite(value) for name,value in positions.items()):
                                    raise ValueError('Joint targets must be named finite numbers')
                                gripper=body.get('gripper')
                                if type(gripper) not in (int,float) or not math.isfinite(gripper) or not 0<=gripper<=100 or body.get('gripper_unit','percent')!='percent':
                                    raise ValueError('Gripper requires percent in [0,100]')
                            else:
                                raise ValueError('Unknown remote control command')
                        elif d.get('body'):raise ValueError('Non-command frame contains body')
                        converted=stream_from_dict(d,principal)
                    except (ValueError,TypeError,KeyError,OverflowError,AssertionError) as exc:
                        rejection={'type':'input_rejected','reason':str(exc)[:512]}
                        if isinstance(d,dict):
                            if type(d.get('sequence'))==int and 0<=d['sequence']<2**64:rejection['sequence']=d['sequence']
                            if isinstance(d.get('input_id'),str) and len(d['input_id'])<=64:rejection['input_id']=d['input_id']
                        await ws.send_json(rejection)
                        continue
                    self.command.publish(converted)
                    last_forwarded=d['sequence']
                elif m.type==web.WSMsgType.BINARY:
                    await ws.send_json({'type':'input_rejected','reason':'Control frames must be JSON text'})
                elif m.type == web.WSMsgType.CLOSE:
                    cause='peer_close'
                    peer_code=m.data
                    browser_reason=m.extra if m.extra in CONTROL_STOP_REASONS else None
                    break
                elif m.type in (web.WSMsgType.CLOSED,web.WSMsgType.CLOSING,web.WSMsgType.ERROR):
                    cause='socket_error' if m.type == web.WSMsgType.ERROR else 'socket_eof'
                    if isinstance(m.data, Exception):error_type=type(m.data).__name__
                    break
            if result.done() and not ws.closed:
                cause='operation_result'
                await ws.send_json({'type':'result','result':asdict(result.result().result)})
            elif self.stopping and cause=='socket_ended':
                cause='dashboard_shutdown'
            if error_type is None and ws.exception() is not None:
                error_type=type(ws.exception()).__name__
                if cause=='socket_ended':cause='socket_error'
        except ConnectionError as exc:
            cause='transport_error'
            error_type=type(exc).__name__
        except asyncio.CancelledError:
            cause='handler_cancelled'
            raise
        except Exception as exc:
            cause='handler_error'
            error_type=type(exc).__name__
            if not ws.closed:await ws.send_json({'type':'error','reason':str(exc)[:512]})
        finally:
            try:
                if control_owner is not None:control_owner.close()
            finally:
                try:
                    if h:h.cancel_goal_async()
                finally:
                    # Both cleanup paths remain operation-scoped. Even an action
                    # cancellation error must close the native lifetime and WS.
                    try:await ws.close()
                    finally:
                        if h is not None:
                            self.get_logger().info('Control stream closed ' + json.dumps({
                                'arm': arm, 'operation': feedback.get('operation_id'),
                                'source': 'browser_leader' if browser_leader else semantics,
                                'cause': cause, 'peer_close_code': peer_code, 'browser_reason': browser_reason,
                                'error_type': error_type, 'duration_s': round(time.monotonic()-started, 2),
                                'last_forwarded_sequence': last_forwarded,
                                'last_reported_accepted_sequence': feedback.get('last_sequence')}))
        return ws
    def destroy_node(self):
        self.graph_observer.close()
        self.stopping=True;self.loop.call_soon_threadsafe(self.loop.stop);self.thread.join(timeout=4);super().destroy_node()
def main():run(DashboardNode)
