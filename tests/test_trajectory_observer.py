from soarm_station.manual_control import ManualControl
from soarm_station.trajectory_observer import ArmTrail, MAX_POINTS, SCOPE_KEYS, TrajectoryObserver
from test_manual_http import config, HOME


def test_dashboard_observer_tracks_independent_encoder_and_reference_under_exact_revision(monkeypatch):
    model=ManualControl(config()['arms'][0])
    clock=[10_000_000_000]
    monkeypatch.setattr('soarm_station.trajectory_observer.time.time_ns', lambda:clock[0])
    state={'arm_id':'arm1','runtime_boot_id':'boot','controller_session':'session','operation_id':'op',
           'operation_epoch':2,'permission':True,'phase':'ACTIVE','operation_type':'TRAJECTORY'}
    read={'positions':dict(HOME),'reference_positions':{**HOME,'wrist_flex':HOME['wrist_flex']+.15},
          'gripper':38.,'reference_gripper':54.,'age_ms':1.,'hold_pending':False}
    scope={k:state[k] for k in SCOPE_KEYS}
    revisions=[7]
    calls=[]
    class Native:
        def call(self, op, **kwargs):
            calls.append(op)
            if op=='snapshot':return {'arms':{'arm1':{**state,**read,'time_ns':clock[0]}}}
            assert op=='trajectory_path' and kwargs['scope']==scope
            revision=revisions[0]
            if revision is None:return {'state':'none'}
            return {'state':'unchanged' if revision==kwargs['known_revision'] else 'active',
                    'scope':dict(scope),'revision':revision}
    observer=TrajectoryObserver('unused',lambda:{'arm1':dict(state)},lambda _arm:model)
    observer.client=Native()
    def step(dt=.1):
        clock[0]+=round(dt*1e9);observer.poll()
    def view(revision=7):
        return observer.view('arm1',scope,revision)
    def measured_point():return model.fk(read['positions'],read['gripper'])['position_m']
    step()
    assert view()=={'measured_segments_m':[], 'reference_geometry':None}
    step();first=measured_point()
    assert view()['measured_segments_m']==[[first]]
    assert view()['reference_geometry']==model.fk(read['reference_positions'],54.)
    assert view()['reference_geometry']['position_m']!=first
    observer.poll()  # duplicate acquisition cannot lengthen the trail
    assert view()['measured_segments_m']==[[first]]
    read['positions']={**HOME,'elbow_flex':HOME['elbow_flex']+.04}
    step();second=measured_point()
    assert view()['measured_segments_m']==[[first,second]]
    read['reference_positions']=None
    step(.65)
    assert view()['measured_segments_m']==[[first,second],[second]]
    assert view()['reference_geometry'] is None
    read['reference_positions']=dict(HOME)
    read['age_ms']=200
    step()
    assert view()['reference_geometry'] is None
    read['age_ms']=3.
    step()
    assert view()['measured_segments_m']==[[first,second],[second],[second]]
    # A replaced path cannot inherit samples or send them on cached-revision requests.
    revisions[0]=8
    step()
    assert view(7)['measured_segments_m']==[] and view(8)['measured_segments_m']==[]
    step()
    assert view(8)['measured_segments_m']==[[second]]
    clock[0]+=600_000_000
    assert view(8)['reference_geometry'] is None
    revisions[0]=None
    step()
    assert view(8)['measured_segments_m']==[]
    revisions[0]=9;step();step()
    assert view(9)['measured_segments_m']==[[second]]
    state.update(phase='HOLD', permission=False, operation_id='')
    before=len(calls);step()
    assert view(9)['measured_segments_m']==[] and len(calls)==before
    assert set(calls)=={'snapshot','trajectory_path'}


def test_trace_is_bounded_and_invalid_scope_cannot_expose_existing_samples():
    scope={'arm_id':'arm1','runtime_boot_id':'boot','controller_session':'s','operation_id':'a','operation_epoch':3}
    trail=ArmTrail(scope,3,0)
    for i in range(MAX_POINTS+9):
        trail.append(i+1,[i,0,0],None)
    observer=TrajectoryObserver('unused',lambda:{},lambda arm:None)
    observer.trails['arm1']=trail
    assert trail.view(MAX_POINTS+10)['measured_segments_m'][0][0]==[9,0,0]
    assert sum(map(len,trail.view(MAX_POINTS+10)['measured_segments_m']))==MAX_POINTS
    for key in SCOPE_KEYS:
        stale={**scope,key:'other' if key!='operation_epoch' else 4}
        assert observer.view('arm1',stale,3)=={'measured_segments_m':[], 'reference_geometry':None}
    assert observer.view('arm1',scope,4)['measured_segments_m']==[]
