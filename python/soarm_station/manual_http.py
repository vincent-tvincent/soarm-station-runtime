"""Kinematics-only dashboard routes. Returned targets use the existing DIRECT stream."""
import asyncio
import json
from aiohttp import web
from .manual_control import ManualControl
from .ipc import Client
from .trajectory_observer import TrajectoryObserver

class ManualRoutes:
    def __init__(self, config, native_socket=None, trajectory_states=None):
        self.arms = {arm['id']: arm for arm in config.get('arms', [])}
        self.clients = {arm: Client(native_socket, timeout_s=15) for arm in self.arms} if native_socket else {}
        self.models = {}
        self.step_locks = {}
        self.projections = {}
        self.projection_locks = {}
        self.observer = (TrajectoryObserver(native_socket, trajectory_states, self.model)
                         if native_socket and trajectory_states is not None else None)

    def model(self, arm):
        if arm not in self.arms:
            raise ValueError('Unknown arm resource')
        if arm not in self.models:
            self.models[arm] = ManualControl(self.arms[arm])
        return self.models[arm]

    async def project_trajectory(self, arm, plan):
        positions=plan.pop('positions')
        openings=plan.pop('gripper_percentages', None)
        key=(plan['scope'], plan['revision'])
        async with self.projection_locks.setdefault(arm, asyncio.Lock()):
            cached=self.projections.get(arm)
            if cached and cached[0]==key:
                return cached[1]
            model=self.model(arm)
            def project():
                result=model.trajectory_tcp(positions)
                if plan.get('operation_type')=='TRAJECTORY' and plan.get('path_space')=='joint':
                    result['waypoint_poses']=model.waypoint_poses(positions, openings)
                return result
            result=await asyncio.to_thread(project)
            self.projections[arm]=(key,result)
            return result

    async def trajectory(self, request):
        arm = request.match_info['arm']
        if arm not in self.arms:
            raise web.HTTPNotFound(text='Unknown arm resource')
        native = self.clients.get(arm)
        if native is None:
            raise web.HTTPServiceUnavailable(text='Native trajectory is unavailable')
        try:
            scope = {'arm_id': arm, **{key: request.query[key] for key in
                     ('runtime_boot_id', 'controller_session', 'operation_id')}}
            scope['operation_epoch'] = int(request.query['operation_epoch'])
            known = request.query.get('known_revision')
            if known is not None:
                known = int(known)
            plan = await asyncio.to_thread(native.call, 'trajectory_path', arm_id=arm,
                                           scope=scope, known_revision=known)
            if plan['state'] == 'active':
                plan.update(await self.project_trajectory(arm, plan))
                # FK runs outside the motor-owner lock. Discard the result if
                # the operation ended or the admitted stream path was replaced.
                checked = await asyncio.to_thread(native.call, 'trajectory_path', arm_id=arm,
                                                  scope=scope, known_revision=plan['revision'])
                if checked['state'] != 'unchanged':
                    plan = {'state': 'none'}
            if plan['state'] in ('active','unchanged'):
                model = self.model(arm)
                plan.update(frame_id=model.frame, tcp_frame=model.tcp)
                observed = self.observer.view(arm, scope, plan['revision']) if self.observer else {
                    'measured_segments_m': [], 'reference_geometry': None, 'reached_waypoint_indices': []}
                plan.update(observed)
            text = await asyncio.to_thread(json.dumps, plan, separators=(',', ':'))
            response = web.Response(text=text, content_type='application/json', zlib_executor_size=8192,
                                    headers={'Cache-Control':'no-store', 'Vary':'Accept-Encoding'})
            response.enable_compression()
            return response
        except (OSError, EOFError) as exc:
            raise web.HTTPServiceUnavailable(text='Native trajectory is unavailable') from exc
        except (KeyError, TypeError, ValueError) as exc:
            raise web.HTTPBadRequest(text=str(exc)) from exc

    async def handle(self, request):
        arm, operation = request.match_info['arm'], request.match_info['operation']
        try:
            model = self.model(arm)
            native = self.clients.get(arm)
            if operation == 'describe' and request.method == 'GET':
                description = model.describe()
                if native is not None and description['available']:
                    try:
                        ready = await asyncio.to_thread(native.call, 'manual_prepare', arm_id=arm)
                        description['native_jog'] = bool(ready)
                    except (ValueError, OSError, EOFError) as exc:
                        description.update(available=False, native_jog=False, reason=str(exc))
                return web.json_response({'schema_version': 1, 'available': True, **description})
            body = await request.json()
            if not isinstance(body, dict):
                raise ValueError('JSON object required')
            positions, gripper = body['positions'], body['gripper']
            if operation == 'fk':
                measured = await asyncio.to_thread(model.fk, positions, gripper)
                measured['jacobian'] = await asyncio.to_thread(model.jacobian_diagnostics, positions)
                target = body.get('target')
                overlay = await asyncio.to_thread(model.fk, target['positions'], target['gripper']) if target else None
                return web.json_response({'measured': measured, 'target': overlay})
            if operation in ('step', 'analog-step'):
                lock = self.step_locks.setdefault(arm, asyncio.Lock())
                if lock.locked():
                    return web.json_response({'message': 'Previous IK calculation is still running'}, status=409)
                async with lock:
                    shared = {'level': body.get('level', 3),
                              'reference_positions': body.get('reference_positions'),
                              'reference_gripper': body.get('reference_gripper')}
                    args = dict(shared)
                    if operation == 'analog-step':
                        args.update(translation=body['translation'], elevation=body['elevation'], roll=body['roll'],
                                    speed_scale=body['speed_scale'], gripper_target=body.get('gripper_target'), dt_s=body['dt_s'])
                        calculate = model.analog_step
                    else:
                        args.update(keys=body.get('keys', []), dt_s=body.get('dt_s', 1/30),
                                    shift=body.get('shift', False), position_only=body.get('position_only', False))
                        calculate = model.step
                    if native is None:
                        result = await asyncio.to_thread(calculate, positions, gripper, **args)
                    else:
                        result = await asyncio.to_thread(native.call, 'manual_calculate', arm_id=arm,
                                                         operation=operation, arguments=dict(args, positions_rad=positions, gripper_percent=gripper))
            elif operation == 'preset':
                result = await asyncio.to_thread(model.preset, body['name'], positions, body.get('reference_gripper',gripper),
                                                 preserve_wrist=body.get('preserve_wrist', False))
            elif operation == 'roll':
                result = await asyncio.to_thread(model.roll_preset, body['name'], positions, body.get('reference_gripper',gripper))
            else:
                raise ValueError('Unknown manual calculation')
            return web.json_response(result)
        except (KeyError, ValueError, TypeError, OSError) as exc:
            if operation == 'describe':
                return web.json_response({'schema_version': 1, 'available': False, 'presets': {}, 'reason': str(exc)})
            return web.json_response({'message': str(exc)}, status=400)

    def mount(self, app):
        if self.observer:
            async def start_observer(_app):
                self.observer.thread.start()
            async def stop_observer(_app):
                await asyncio.to_thread(self.observer.close)
            app.on_startup.append(start_observer)
            app.on_cleanup.append(stop_observer)
        if self.clients:
            async def cleanup(_app):
                for client in self.clients.values():
                    client.close()
            app.on_cleanup.append(cleanup)
        app.router.add_get('/api/manual/{arm}/trajectory', self.trajectory)
        app.router.add_get('/api/manual/{arm}/{operation:describe}', self.handle)
        app.router.add_post('/api/manual/{arm}/{operation:fk|step|analog-step|preset|roll}', self.handle)
        return self
