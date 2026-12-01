"""Manual calculation routes with local aiohttp clients; no devices or ROS."""
import asyncio
import copy
import math
from pathlib import Path
import threading

from aiohttp import web
from aiohttp.test_utils import TestClient,TestServer
import pytest

from soarm_station.manual_http import ManualRoutes


NAMES=('shoulder_pan','shoulder_lift','elbow_flex','wrist_flex','wrist_roll')
HOME=dict(zip(NAMES,map(math.radians,(0.,-50.,65.,0.,0.))))


def config():
    return {'arms':[{'id':'arm1','backend':'mock','base_frame':'arm1_base',
        'urdf':str(Path(__file__).resolve().parents[1]/'models/so101/so101.urdf'),
        'tcp_frame':'gripper_frame_link',
        'joints':[{'name':name,'min_rad':-2.8,'max_rad':2.8,'velocity_rad_s':2.} for name in NAMES],
        'gripper':{'name':'gripper','velocity_percent_s':100.},
        'manual_control':{'poses':{'home':{'positions':dict(HOME),'gripper':'preserve'}}}}]}


async def client_case(configuration,scenario,models=None):
    routes=ManualRoutes(configuration);app=web.Application();routes.mount(app)
    if models:routes.models.update(models)
    server=TestServer(app);await server.start_server()
    async with TestClient(server) as client:await scenario(client,routes)


def test_describe_and_fk_return_geometry_and_distinct_overlay_without_actuation_interfaces():
    configuration=config();before=copy.deepcopy(configuration)
    async def check(client,routes):
        async with client.get('/api/manual/arm1/describe') as response:
            assert response.status==200;description=await response.json()
        assert description['available'] and description['presets']=={'home':True,'fold':False}
        assert description['joint_names']==list(NAMES) and description['geometry_is_collision_check'] is False
        assert description['frame_id']=='arm1_base' and description['tcp_frame']=='gripper_frame_link'
        target={**HOME,'shoulder_pan':.1}
        body={'positions':HOME,'gripper':41.,'target':{'positions':target,'gripper':35.}}
        async with client.post('/api/manual/arm1/fk',json=body) as response:
            assert response.status==200;result=await response.json()
        assert result['measured']['gripper_percent']==41. and result['target']['gripper_percent']==35.
        assert result['measured']['position_m']!=result['target']['position_m']
        assert result['measured']['units']=={'position':'m','joint':'rad','gripper':'percent'}
        assert len([j for j in result['measured']['joints'] if j['role']=='joint'])==5
        assert all(len(segment['start_m'])==len(segment['end_m'])==3 for segment in result['measured']['segments'])
        assert 'permission' not in result and 'operation_id' not in result
        async with client.post('/api/manual/arm1/fk',json={'positions':HOME,'gripper':41.}) as response:
            assert (await response.json())['target'] is None
        assert routes.model('arm1') is routes.models['arm1']
    asyncio.run(client_case(configuration,check));assert configuration==before


def test_step_uses_admitted_body_and_gripper_reference_without_changing_measurements():
    configuration=config();reference={**HOME,'shoulder_pan':.01}
    body={'positions':dict(HOME),'gripper':70.,'reference_positions':reference,
          'reference_gripper':40.,'keys':['BracketRight'],'dt_s':.01,'level':1,'position_only':True}
    before=copy.deepcopy(body)
    async def check(client,routes):
        async with client.post('/api/manual/arm1/step',json=body) as response:
            assert response.status==200;result=await response.json()
        assert result['status']=='OK' and result['target']['positions']==reference
        assert result['target']['gripper']==pytest.approx(40.1)
        assert result['target']['gripper_unit']=='percent'
        assert result['geometry']['gripper_percent']==pytest.approx(40.1)
        assert result['dt_s']==.01 and result['level']==1
        no_keys={**body,'keys':[],'dt_s':.9}
        async with client.post('/api/manual/arm1/step',json=no_keys) as response:
            idle=await response.json();assert response.status==200
        assert idle['status']=='IDLE' and idle['dt_s']==.1
        assert idle['target']['positions']==reference and idle['target']['gripper']==40.
    asyncio.run(client_case(configuration,check));assert body==before


def test_home_and_roll_presets_return_named_targets_and_explicit_unavailable_errors():
    current={**HOME,'shoulder_pan':.2,'wrist_roll':.3}
    async def check(client,routes):
        async with client.post('/api/manual/arm1/preset',json={'name':'home','positions':current,'gripper':37.,'reference_gripper':23.,'preserve_wrist':True}) as response:
            assert response.status==200;result=await response.json()
        assert result['name']=='home' and result['target']['positions']=={**HOME,'wrist_roll':.3}
        assert result['target']['gripper']==23.
        async with client.post('/api/manual/arm1/roll',json={'name':'plus_90','positions':current,'gripper':37.,'reference_gripper':23.}) as response:
            assert response.status==200;rolled=await response.json()
        assert rolled['target']['positions']['wrist_roll']==pytest.approx(math.pi/2)
        assert rolled['target']['positions']['shoulder_pan']==current['shoulder_pan']
        assert rolled['target']['gripper']==23.
        for endpoint,payload in [('preset',{'name':'fold'}),('roll',{'name':'unknown'})]:
            async with client.post('/api/manual/arm1/'+endpoint,json={**payload,'positions':current,'gripper':37.}) as response:
                assert response.status==400 and (await response.json())['message']
    asyncio.run(client_case(config(),check))


def test_malformed_inputs_unknown_arms_and_missing_models_fail_as_data_not_server_errors():
    configuration=config();configuration['arms'].append({'id':'no_model','joints':copy.deepcopy(configuration['arms'][0]['joints'])})
    async def check(client,routes):
        for identifier in ('missing','no_model'):
            async with client.get('/api/manual/'+identifier+'/describe') as response:
                body=await response.json();assert response.status==200 and body['available'] is False and body['reason']
        for endpoint,payload in [('fk',None),('fk',{}),('fk',{'positions':HOME,'gripper':True}),
                                 ('step',{'positions':HOME,'gripper':50,'keys':'KeyK'}),
                                 ('step',{'positions':HOME,'gripper':50,'level':True}),
                                 ('preset',{'positions':HOME,'gripper':50,'name':'home','preserve_wrist':'yes'})]:
            async with client.post('/api/manual/arm1/'+endpoint,json=payload) as response:
                assert response.status==400 and (await response.json())['message']
        async with client.post('/api/manual/no_model/fk',json={'positions':HOME,'gripper':50}) as response:
            assert response.status==400
        async with client.get('/api/manual/arm1/fk') as response:assert response.status==405
    asyncio.run(client_case(configuration,check))


def test_busy_step_returns_409_without_blocking_describe_or_an_independent_arm():
    entered=threading.Event();release=threading.Event();calls=[]
    class Model:
        def __init__(self,slow=False):self.slow=slow
        def describe(self):return {'available':True,'presets':{}}
        def step(self,positions,gripper,**kwargs):
            calls.append((self.slow,copy.deepcopy(kwargs)))
            if self.slow:entered.set();release.wait(2)
            return {'status':'OK','target':{'positions':positions,'gripper':kwargs['reference_gripper']}}
    configuration=config();configuration['arms'].append({**copy.deepcopy(configuration['arms'][0]),'id':'arm2'})
    async def check(client,routes):
        payload={'positions':HOME,'gripper':70.,'reference_gripper':40.,'reference_positions':HOME,'keys':[]}
        async def post(arm):
            async with client.post('/api/manual/'+arm+'/step',json=payload) as response:return response.status,await response.json()
        first=asyncio.create_task(post('arm1'))
        try:
            assert await asyncio.to_thread(entered.wait,1)
            status,body=await post('arm1');assert status==409 and 'still running' in body['message']
            async with client.get('/api/manual/arm1/describe') as response:assert response.status==200
            status,body=await post('arm2');assert status==200 and body['target']['gripper']==40.
        finally:release.set()
        status,body=await first;assert status==200 and body['target']['gripper']==40.
        assert len(calls)==2
    asyncio.run(client_case(configuration,check,{'arm1':Model(True),'arm2':Model()}))


def test_active_trajectory_route_uses_the_native_path_and_exact_operation_identity(monkeypatch):
    from soarm_station import control
    from soarm_station.worker import Runtime
    from types import SimpleNamespace

    monkeypatch.setattr(control, 'now', lambda: 10.)
    configuration = config()
    arm = control.ArmController(configuration['arms'][0], configuration, 'boot', {})
    arm.q = dict(HOME)
    arm.gripper = 42.
    arm.sample_time = 10.
    destination = {**HOME, 'shoulder_pan': HOME['shoulder_pan'] + .5}
    def waypoint(q):
        return {'time_s':1., 'positions':q, 'gripper':42.}
    calls = []
    class Local:
        def call(self, kind, **kwargs):
            calls.append(kind)
            return Runtime.call(SimpleNamespace(arms={'arm1':arm}), {'op':kind, **kwargs})
    async def check(client, routes):
        routes.clients['arm1'] = Local()
        arm.set_permission(True, 'external-operator', arm.session)
        grant = arm.begin({'principal':'external-operator', 'runtime_boot_id':'boot','controller_session':arm.session,
                           'operation_type':'TRAJECTORY','mode':'STREAM'})
        scope = {key:str(grant[key]) for key in ('runtime_boot_id','controller_session','operation_id','operation_epoch')}
        url = '/api/manual/arm1/trajectory'
        async def read(**params):
            async with client.get(url,params={**scope,**params}) as response:
                assert response.status==200 and response.headers['Cache-Control']=='no-store'
                return await response.json()
        assert (await read())['state']=='none'
        def replace(waypoints, revision):
            arm.input({**{key:grant[key] for key in ('runtime_boot_id','controller_session','operation_id','operation_epoch','window_id')},
                       'principal':'external-operator', 'sequence':revision, 'semantic_revision':revision,
                       'input_id':str(revision), 'frame_kind':'COMMAND','body':{'points':waypoints}})
        replace([waypoint(destination)],1)
        before = (arm.backend.writes,dict(arm.windows))
        plan = await read()
        assert plan['state']=='active' and plan['waypoint_count']==1 and plan['scope']['operation_id']==grant['operation_id']
        assert plan['path_space']=='joint' and plan['operation_type']=='TRAJECTORY' and plan['eligible_waypoint_count']==1
        assert plan['frame_id']=='arm1_base' and plan['tcp_frame']=='gripper_frame_link'
        points = plan['points_m']
        model=routes.model('arm1')
        assert points[0]==model.fk(HOME,42.)['position_m']
        assert points[-1]==pytest.approx(model.fk(destination,42.)['position_m'])
        middle={name:(HOME[name]+destination[name])/2 for name in HOME}
        assert points[len(points)//2]==pytest.approx(model.fk(middle,42.)['position_m'])
        for key in scope:
            assert (await read(**{key:'0' if key=='operation_epoch' else 'other'}))['state']=='none'
        assert (await read(known_revision=plan['revision']))['state']=='unchanged'
        assert (arm.backend.writes,arm.windows)==before
        replace([waypoint(HOME)],2)
        replacement = await read(known_revision=plan['revision'])
        assert replacement['revision']!=plan['revision'] and replacement['points_m'][-1]==points[0]
        arm._hold('CANCELED')
        assert (await read(known_revision=replacement['revision']))['state']=='none'
        assert set(calls)=={'trajectory_path'}
    try:asyncio.run(client_case(configuration,check))
    finally:arm.pool.shutdown()


def test_trajectory_projection_is_discarded_when_operation_ends_during_fk():
    async def check(client, routes):
        class Source:
            def call(self, kind, **kwargs):
                if kwargs['known_revision'] is not None:
                    return {'state':'none'}
                return {'state':'active','scope':kwargs['scope'],'revision':4,'positions':[HOME,HOME]}
        routes.clients['arm1'] = Source()
        async with client.get('/api/manual/arm1/trajectory',
                              params={'runtime_boot_id':'b','controller_session':'c','operation_id':'o','operation_epoch':1}) as response:
            assert await response.json()=={'state':'none'}
    asyncio.run(client_case(config(),check))


def test_cartesian_tcp_path_appears_only_after_planner_admission_and_clears_at_completion(monkeypatch):
    from soarm_station import control, kinematics
    from threading import Event

    monkeypatch.setattr(control, 'now', lambda: 10.)
    cfg=config()
    arm=control.ArmController(cfg['arms'][0],cfg,'boot',{})
    arm.q=dict(HOME);arm.gripper=42.;arm.sample_time=10.
    dest={**HOME,'shoulder_pan':HOME['shoulder_pan']+.1}
    release=Event()
    def planner(*args):
        assert release.wait(timeout=2)
        return [{'time_s':1.,'positions':dest,'gripper':42.}]
    monkeypatch.setattr(kinematics,'plan_cartesian',planner)
    try:
        arm.set_permission(True,'external-operator',arm.session)
        grant=arm.begin({'principal':'external-operator','runtime_boot_id':'boot','controller_session':arm.session,
                         'operation_type':'TRAJECTORY','mode':'INLINE','payload_kind':'CARTESIAN_TARGET',
                         'cartesian':[{'frame_id':'arm1_base','position':[.1,.2,.3],'duration_s':1.}]})
        scope={key:grant[key] for key in ('arm_id','runtime_boot_id','controller_session','operation_id','operation_epoch')}
        assert arm.phase=='PREPARING' and arm.trajectory_path(scope)=={'state':'none'}
        release.set();arm.plan_job.result(timeout=2)
        assert arm.trajectory_path(scope)=={'state':'none'}  # Still waiting for owner admission.
        arm._tick(10.,.01)
        admitted=arm.trajectory_path(scope)
        assert admitted['state']=='active' and admitted['positions']==[HOME,dest]
        assert admitted['path_space']=='cartesian' and admitted['eligible_waypoint_count']==1
        assert admitted['gripper_percentages']==[42.,42.]
        arm.q=dest;arm.sample_time=11.
        arm._tick(11.,1.)
        assert arm.completed[scope['operation_id']]['reason']=='PATH_COMPLETE'
        assert arm.trajectory_path(scope, admitted['revision'])=={'state':'none'}
    finally:
        release.set();arm.pool.shutdown()


def test_known_trajectory_revision_still_updates_measured_trail_and_reference():
    async def check(client, routes):
        scope={'arm_id':'arm1','runtime_boot_id':'boot','controller_session':'controller','operation_id':'operation','operation_epoch':3}
        revision=4
        class Source:
            def call(self, kind, **kwargs):
                assert kind=='trajectory_path' and kwargs['scope']==scope
                if not active[0]:return {'state':'none'}
                result={'state':'unchanged','scope':dict(scope),'revision':revision}
                if kwargs['known_revision']!=revision:
                    result.update(state='active',positions=[HOME,{**HOME,'elbow_flex':HOME['elbow_flex']+.05}])
                return result
        class Observations:
            def view(self, arm, s, r):
                assert arm=='arm1' and s==scope and r==revision
                return {'measured_segments_m':segments[0],'reference_geometry':reference[0]}
        active=[True];segments=[[]];reference=[None]
        routes.clients['arm1']=Source()
        routes.observer=Observations()
        query={k:str(v) for k,v in scope.items() if k!='arm_id'}
        async def request(**extra):
            async with client.get('/api/manual/arm1/trajectory',params={**query,**extra}) as response:
                assert response.status==200
                return await response.json()
        first=await request()
        assert first['state']=='active' and len(first['points_m'])>=2 and first['reference_geometry'] is None
        segments[0]=[[[.2,0,.1],[.2,.001,.1]], [[.3,.01,.12]]]
        reference[0]=routes.model('arm1').fk(HOME,37.)
        same=await request(known_revision=revision)
        assert same['state']=='unchanged' and 'points_m' not in same
        assert same['frame_id']==first['frame_id'] and same['tcp_frame']==first['tcp_frame']
        assert same['measured_segments_m']==segments[0] and same['reference_geometry']==reference[0]
        active[0]=False
        assert await request(known_revision=revision)=={'state':'none'}
    asyncio.run(client_case(config(),check))


def test_waypoint_eligibility_follows_the_active_segment_and_restarts_for_a_new_path(monkeypatch):
    from soarm_station import control
    cfg = config()
    arm = control.ArmController(cfg['arms'][0], cfg, 'boot', {})
    clock = [10.]
    monkeypatch.setattr(control, 'now', lambda: clock[0])
    arm.q = dict(HOME)
    arm.gripper = 42.
    arm.sample_time = clock[0]
    arm.set_permission(True, 'test', arm.session)
    grant = arm.begin({'principal':'test','runtime_boot_id':'boot','controller_session':arm.session,
                       'operation_type':'TRAJECTORY','mode':'STREAM'})
    scope = {k:grant[k] for k in ('arm_id','runtime_boot_id','controller_session','operation_id','operation_epoch')}
    pts = [{'time_s':t,'positions':{**HOME,'shoulder_pan': HOME['shoulder_pan']+x}}
           for t,x in [(1.,.1),(2.,.2),(3.,0.)]]
    def replace(rev):
        g=arm.feedback()
        arm.input({**{k:g[k] for k in ('runtime_boot_id','controller_session','operation_id','operation_epoch','window_id')},
                   'principal':'test','sequence':rev,'semantic_revision':rev,
                   'input_id':str(rev),'frame_kind':'COMMAND','body':{'points':pts}})
    replace(1)
    plan=arm.trajectory_path(scope)
    for elapsed, eligible in [(0.,1),(.9,1),(1.,2),(2.1,3),(7.,3)]:
        clock[0]=10.+elapsed
        p=arm.trajectory_path(scope,plan['revision'])
        assert p['state']=='unchanged' and p['eligible_waypoint_count']==eligible and p['path_space']=='joint'
    arm.sample_time=clock[0]
    replace(2)
    fresh=arm.trajectory_path(scope,plan['revision'])
    assert fresh['state']=='active' and fresh['eligible_waypoint_count']==1


def test_joint_waypoint_geometry_is_compact_cached_per_revision_and_compressed(monkeypatch):
    async def check(client,routes):
        arm='arm1';scope={'arm_id':arm,'runtime_boot_id':'b','controller_session':'c','operation_id':'op','operation_epoch':1}
        params={k:str(v) for k,v in scope.items() if k!='arm_id'}
        destination={**HOME,'wrist_flex':HOME['wrist_flex']+.07}
        r=[1];space=['joint']
        class Source:
            def call(self,kind,**kwargs):
                assert kind=='trajectory_path' and kwargs['scope']==scope
                common={'scope':dict(scope),'operation_type':'TRAJECTORY','path_space':space[0],
                        'revision':r[0],'eligible_waypoint_count':1}
                if r[0]==kwargs['known_revision']:return {**common,'state':'unchanged'}
                return {**common,'state':'active','positions':[dict(HOME),destination,destination],'gripper_percentages':[50.,20.,70.]}
        routes.clients[arm]=Source()
        model=routes.model(arm);original=model.waypoint_poses;calls=[]
        def project(points, open_jaws):
            calls.append(len(points));return original(points,open_jaws)
        monkeypatch.setattr(model,'waypoint_poses',project)
        async def read(**extra):
            async with client.get('/api/manual/arm1/trajectory',params={**params,**extra},
                                  headers={'Accept-Encoding':'gzip'}) as response:
                assert response.status==200 and response.headers['Content-Encoding']=='gzip'
                assert response.headers['Cache-Control']=='no-store' and 'Accept-Encoding' in response.headers['Vary']
                return await response.json()
        first=await read()
        assert [p['index'] for p in first['waypoint_poses']]==[0,1]
        target=first['waypoint_poses'][0]
        assert target['points_m'][-1]==model.fk(destination,20.)['position_m']
        assert target['points_m']==first['waypoint_poses'][1]['points_m']
        assert target['jaw_points_m']!=first['waypoint_poses'][1]['jaw_points_m']
        assert first['reached_waypoint_indices']==[]
        assert (await read())['waypoint_poses']==first['waypoint_poses'] and calls==[3]
        same=await read(known_revision=1)
        assert same['state']=='unchanged' and same['path_space']=='joint'
        assert 'waypoint_poses' not in same and same['reached_waypoint_indices']==[]
        r[0]=2;space[0]='cartesian'
        updated=await read(known_revision=1)
        assert updated['state']=='active' and updated['points_m'] and 'waypoint_poses' not in updated
    asyncio.run(client_case(config(), check))
