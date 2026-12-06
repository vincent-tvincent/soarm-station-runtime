"""Correlate explicit HTTP Hold acknowledgements with read-only status samples."""
import time


class ScopedHoldHistory:
    def __init__(self):
        self._by_arm = {}

    def remember(self, request, response, client_stop_reason=None):
        """Only the HTTP handler calls this, using the native reply and validated request."""
        if response.get('success') is not True:
            return
        record = response.get('hold_receipt')
        if not isinstance(record, dict):
            return
        arm = request['arm_id']
        if (record.get('arm_id') != arm or record.get('controller_session') != request['controller_session']
                or 'previous_operation_id' not in record or record['previous_operation_id'] != request['operation_id']
                or not isinstance(record.get('runtime_boot_id'), str) or not record['runtime_boot_id']
                or type(record.get('operation_epoch')) is not int or record['operation_epoch'] < 1
                or type(record.get('confirmed_sequence')) is not int or record['confirmed_sequence'] < 0
                or not isinstance(record.get('reason'), str) or not record['reason']
                or record['reason'] != response.get('message')):
            return
        fields = ('arm_id', 'runtime_boot_id', 'controller_session', 'operation_epoch',
                  'previous_operation_id', 'confirmed_sequence', 'reason')
        receipt = {field: record[field] for field in fields}
        receipt['origin'] = 'scoped_http_hold'
        receipt['scope'] = 'idle_grant' if record['previous_operation_id'] is None else 'operation'
        completion = record.get('preceding_completion')
        if (receipt['scope'] == 'idle_grant' and isinstance(completion, dict)
                and isinstance(completion.get('operation_id'), str) and completion['operation_id']
                and isinstance(completion.get('reason'), str) and completion['reason']):
            receipt['preceding_completion'] = {key: completion[key] for key in ('operation_id', 'reason')}
        if client_stop_reason is not None:
            receipt['client_stop_reason'] = client_stop_reason
        # Out-of-order replies must not overwrite the receipt for a newer sample.
        # One event-loop writer publishes an immutable tuple for status readers.
        self._by_arm[arm] = (receipt, *self._by_arm.get(arm, ())[:7])

    def for_status(self, status):
        """Enrich the sample only. No field here is a clearance or admission decision."""
        if (status.get('phase') != 'HOLD' or status.get('permission') is not False
                or status.get('operation_id') != '' or status.get('feedback_valid') is not True
                or type(status.get('operation_epoch')) is not int
                or type(status.get('sample_sequence')) is not int):
            return status
        header = status.get('header')
        stamp = header.get('stamp') if isinstance(header, dict) else None
        age_ms = status.get('feedback_age_ms')
        if (not isinstance(stamp, dict) or type(stamp.get('sec')) is not int or type(stamp.get('nanosec')) is not int
                or not 0 <= stamp['nanosec'] < 1_000_000_000
                or type(age_ms) is not int or age_ms < 0):
            return status
        elapsed = time.time_ns() - (stamp['sec'] * 1_000_000_000 + stamp['nanosec'])
        # OperationStatus.feedback_valid can remain cached after its publisher stops.
        if elapsed < 0 or elapsed + age_ms * 1_000_000 >= 150_000_000:
            return status
        for record in self._by_arm.get(status.get('arm_id'), ()):
            if (record['runtime_boot_id'] == status.get('runtime_boot_id')
                    and record['controller_session'] == status.get('controller_session')
                    and record['operation_epoch'] == status['operation_epoch']
                    and record['reason'] == status.get('fault')
                    and status['sample_sequence'] > record['confirmed_sequence']):
                return {**status, 'confirmed_scoped_hold': dict(record)}
        return status
