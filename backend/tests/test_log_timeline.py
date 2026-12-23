import gzip
from pathlib import Path
from app.core.jsonl_telemetry import JsonlFile
from app.core.event_contracts import serialize_event
from test_generation_timeline import timeline
from test_diagnostics_export import export_case


def test_timeline_and_owner_export_include_rotated_events(export_case):
    client,ids,event,write,path,url=export_case
    original=event();write(original)
    file=JsonlFile(path,8192,5)
    try:
        file._ensure();file._rotate();file.maintain()
        archive,=list(path.parent.glob(path.name+'.*.gz'))
        assert original.event_id in gzip.decompress(archive.read_bytes()).decode()
        viewed=client.get(f"/api/admin/generation-runs/{ids['run_id']}/timeline").json()
        assert any(e['event']['event_id']==original.event_id for e in viewed['entries'])
        downloaded=client.post(url)
        assert downloaded.status_code==200 and original.event_id not in downloaded.text
        assert [e['event']['event_type'] for e in downloaded.json()['entries']]==['GENERATION_STARTED']
        assert viewed['completeness']['state'] in {'unknown','partial'}
    finally:file.close()


def test_archive_expiry_invalidates_existing_timeline_cursor(timeline):
    client,ids,event,write,path,url=timeline
    first,second=event(),event('GENERATION_COMPLETED');write(first,second)
    file=JsonlFile(path,8192,5)
    try:
        file._ensure();file._rotate();file.maintain()
        response=client.get(url,params={'pageSize':1});assert response.status_code==200
        cursor=response.json()['next_cursor'];assert cursor
        file.retention_days=0;file.maintain()
        result=client.get(url,params={'pageSize':1,'cursor':cursor})
        assert result.status_code==409 and result.json()['error']['code']=='TIMELINE_CHANGED'
    finally:file.close()
