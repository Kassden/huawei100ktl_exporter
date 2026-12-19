"""Conservative observation-based sampling; no astronomical night inference."""
import math

POLICY_VERSION = 1
ALARM_FIELDS = (
    'alarm_1', 'alarm_2', 'alarm_3', 'highest_priority_alarm_code',
    'number_of_critical_alarms', 'number_of_major_alarms',
    'number_of_minor_alarms', 'number_of_warning_alarms',
)
HEARTBEAT_FIELDS = ('active_power', 'inverter_state', 'device_state', *ALARM_FIELDS)


def pv_input(field):
    if field.startswith('pv') and field.endswith(('_voltage', '_current')):
        return int(field[2:].split('_')[0])
    return None


def standby_no_irradiation(telemetry, *, clock_synchronized, current_identity):
    """32000 is a bitfield, 32089 an enum. Unknown bits fail open to full."""
    if not clock_synchronized or not current_identity:
        return False
    values = [telemetry.get(k) for k in HEARTBEAT_FIELDS]
    if any(isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) for v in values):
        return False
    return (telemetry['device_state'] == 0xA000
            and telemetry['inverter_state'] == 1
            and abs(telemetry['active_power']) <= 0.1
            and all(telemetry[k] == 0 for k in ALARM_FIELDS))
