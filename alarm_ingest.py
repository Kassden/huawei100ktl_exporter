"""Optional per-device durable alarm inbox client; no production calls at import."""
import asyncio
import os
import requests


def event_envelope(record):
    fields, tags = record.fields, record.tags
    event = dict(eventId=record.payload_hash, sourceTime=record.source_ts,
                 eventType=tags['event_type'], sourceField=tags['source_field'],
                 alarmCode=int(fields['alarm_code']), severity=tags['severity'])
    for source, target in [('source_bit', 'sourceBit'), ('previous_value', 'previousValue'), ('current_value', 'currentValue'), ('initial_active', 'initialActive')]:
        if source in fields:
            event[target] = bool(fields[source]) if source == 'initial_active' else fields[source]
    return event


def configuration_state():
    url, token = os.getenv('ALARM_INGEST_URL'), os.getenv('ALARM_INGEST_TOKEN')
    if not url and not token:
        return "opted_out"
    return "configured" if url and token and url.startswith('https://') else "invalid_configuration"


async def deliver(records):
    url, token = os.getenv('ALARM_INGEST_URL'), os.getenv('ALARM_INGEST_TOKEN')
    if not url and not token:
        return {r.payload_hash for r in records}  # legacy opt-out
    if not url or not token or not url.startswith('https://'):
        return set()  # partial/unsafe configuration must retain rows
    events = [event_envelope(r) for r in records[:100]]
    try:
        response = await asyncio.to_thread(requests.post, url,
            json={'schemaVersion': 1, 'events': events},
            headers={'Authorization': f'Bearer {token}'}, timeout=(5, 10), allow_redirects=False)
        if response.status_code != 200 or len(response.content) > 65536:
            return set()
        accepted = response.json().get('acceptedEventIds')
        if not isinstance(accepted, list) or not all(isinstance(v, str) for v in accepted):
            return set()
        return set(accepted) & {e['eventId'] for e in events}
    except (requests.RequestException, ValueError, TypeError):
        return set()
