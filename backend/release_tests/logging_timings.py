"""One controlled stream: compare client first delta with server monotonic TTFT and reconnect."""
import asyncio
import json
from pathlib import Path
from logging_load import LoggingAcceptance


async def main(root):
    a=LoggingAcceptance(root);client=await a.login(0)
    try:
        before=await a.metrics();row=await a.first(client,a.seed[0]['scoped'],prompt='slow-mock controlled TTFT')
        assert 'meta' in row;await a.stop(client,row)
        rid=row['meta']['generationRunId']
        response=await client.get(f'/api/admin/generation-runs/{rid}/timeline');assert response.status_code==200
        events=response.json()['entries']
        first=[entry['event']['metadata']['ttft_ms'] for entry in events if entry['event']['event_type']=='AI_FIRST_CONTENT']
        assert len(first)==1 and 900<=first[0]<3000
        replay=await client.get(f'/api/generation-runs/{rid}/stream',params={'conversation_id':a.seed[0]['scoped'],'assistant_message_id':row['meta']['assistantMessageId']})
        assert replay.status_code==200 and rid in replay.text
        after=await a.metrics();key="acceptance_mock_calls_total[('kind', 'stream')]"
        # A fresh finite-label Counter has no stream child until its first increment.
        assert after[key]-before.get(key,0)==1
        report={'server_ttft_ms':first[0],'client_first_delta_ms':row['seconds']*1000,'calls_including_reconnect':1,'timeline_state':response.json()['completeness']['state']}
        (Path(root)/'timings.json').write_text(json.dumps(report,indent=2));print(json.dumps(report))
    finally:await client.aclose()


if __name__=='__main__':
    import sys
    asyncio.run(main(Path(sys.argv[1])))
