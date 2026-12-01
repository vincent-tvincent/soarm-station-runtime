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
    assert view()=={'measured_segments_m':[], 'reference_geometry':None, 'reached_waypoint_indices':[]}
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
        assert observer.view('arm1',stale,3)=={'measured_segments_m':[], 'reference_geometry':None, 'reached_waypoint_indices':[]}
    assert observer.view('arm1',scope,4)['measured_segments_m']==[]


def test_reach_uses_fresh_full_pose_and_native_segment_eligibility():
    from soarm_station.trajectory_observer import WaypointProgress
    cfg={'joints':[{'name':'pan','goal_tolerance_rad':.03},{'name':'wrist','goal_tolerance_rad':.01}],
         'gripper':{'goal_tolerance_percent':2.}}
    base={'pan':0.,'wrist':0.}
    a={'pan':.15,'wrist':.04}; b={'pan':.35,'wrist':.20}
    track=WaypointProgress(cfg,[base,a,b,a])
    track.eligible(1,100)
    track.sample(95,a)  # Acquired before segment one was confirmed.
    track.sample(105,dict(a,wrist=.06))  # Tight per-joint tolerance.
    assert track.reached==set()
    track.sample(120,a)
    assert track.reached=={0}  # The identical final waypoint is still in the future.
    track.eligible(2,130)
    track.sample(140,a)
    assert track.reached=={0}
    track.eligible(3,150)
    track.sample(145,b)  # Fresh observation at the preceding segment's boundary.
    assert track.reached=={0,1}
    track.sample(155,a)
    assert track.reached=={0,1,2}


def test_joining_late_or_sample_gap_never_backfills_missed_targets():
    from soarm_station.trajectory_observer import WaypointProgress
    cfg={'joints':[{'name':'joint'}]}
    q={'joint':0.};detour={'joint':1.}
    track=WaypointProgress(cfg,[q,q,detour,q])
    track.eligible(3,900)  # Arrived when the final return segment was already running.
    track.sample(905,q)
    assert track.reached=={2}
    progress=WaypointProgress(cfg,[q,q,detour,q])
    trail=ArmTrail({'arm_id':'arm1'},3,0,progress)
    progress.eligible(1,100);progress.sample(101,detour)
    trail.interrupted()  # Monitoring was blind during waypoint one's visit.
    progress.eligible(3,900);progress.sample(901,q)
    assert progress.reached=={2}
    assert trail.view(1000)['reached_waypoint_indices']==[2]


def test_joint_progress_is_scoped_and_cleared_after_revision_replacement(monkeypatch):
    model=ManualControl(config()['arms'][0])
    clk=[20_000_000_000];monkeypatch.setattr('soarm_station.trajectory_observer.time.time_ns',lambda:clk[0])
    scope={'arm_id':'arm1','runtime_boot_id':'b','controller_session':'s','operation_id':'op','operation_epoch':2}
    state={**scope,'phase':'ACTIVE','operation_type':'TRAJECTORY','permission':True}
    destination={**HOME,'wrist_flex':HOME['wrist_flex']+.1}
    rev=[2];path=[[HOME,destination,HOME]];count=[1];meas=[dict(HOME)]
    class Native:
        def call(self,op,**kwargs):
            if op=='snapshot':
                return {'arms':{'arm1':{**state,'time_ns':clk[0]-1_000_000,'age_ms':1.,'positions':meas[0],
                    'gripper':42.,'reference_positions':None}}}  # Actual jaw differs from the preserved 30% FK opening.
            assert op=='trajectory_path'
            if not state['operation_id']:return {'state':'none'}
            info={'scope':scope,'revision':rev[0],'operation_type':'TRAJECTORY','path_space':'joint',
                  'eligible_waypoint_count':count[0]}
            if kwargs['known_revision']==rev[0]:return {**info,'state':'unchanged'}
            return {**info,'state':'active','positions':path[0],'gripper_percentages':[30.]*len(path[0])}
    o=TrajectoryObserver('unused',lambda:{'arm1':state},lambda _:model);o.client=Native()
    def step():
        clk[0]+=100_000_000;o.poll()
        return o.view('arm1',scope,rev[0])['reached_waypoint_indices']
    assert step()==[] and step()==[]
    meas[0]=destination
    assert step()==[0]  # Raw JointTrajectory admitted only the body joints; jaw drift cannot block arrival.
    rev[0]=3;count[0]=2;path[0]=[destination,HOME,destination]
    assert step()==[]
    assert o.view('arm1',scope,2)['reached_waypoint_indices']==[]
    assert step()==[1]
    state.update(permission=False,operation_id='',phase='HOLD')
    assert step()==[]


def test_slow_encoder_can_reach_an_observed_waypoint_after_two_more_segments_open():
    from soarm_station.trajectory_observer import WaypointProgress
    cfg={'joints':[{'name':'pan','goal_tolerance_rad':.01}]}
    zero={'pan':0.}
    a,b,c,d=({'pan':v} for v in [.1,.2,.3,.4])
    p=WaypointProgress(cfg,[zero,a,b,c,d])
    for count in (1,2,3):
        p.eligible(count,100*count)
        p.sample(100*count+1,zero)
    assert not p.reached  # Time alone does not retire the first two points.
    p.sample(330,a)
    assert p.reached=={0}
    p.eligible(4,400)
    p.sample(410,c)
    p.sample(420,b) # Late return through a skipped target cannot backfill B.
    assert p.reached=={0,2}
    p.sample(430,d)
    assert p.reached=={0,2,3}


def test_coincident_unreached_targets_are_not_all_claimed_from_one_sample():
    from soarm_station.trajectory_observer import WaypointProgress
    p=WaypointProgress({'joints':[{'name':'pan'}]},[{'pan':0.},{'pan':1.},{'pan':1.}])
    p.eligible(1,100);p.sample(120,{'pan':0.})
    p.eligible(2,150);p.sample(180,{'pan':1.})
    assert p.reached=={1}
    p.sample(200,{'pan':1.})
    assert p.reached=={1}
