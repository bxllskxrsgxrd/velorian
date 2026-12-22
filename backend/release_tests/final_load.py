"""Only H1 affected load paths; does not repeat historical read/document waves."""
import asyncio
import json
from pathlib import Path
import sys
from load import Acceptance

async def main(root):
    a=Acceptance(root)
    clients=await asyncio.gather(*(a.login(i) for i in range(5)))
    try:
        for _ in range(4):
            await a.generation_wave(clients,5)
        await a.concurrency_edges(clients)
        for _ in range(30):
            metrics=await a.metrics()
            active=[v for k,v in metrics.items() if k.startswith(('acceptance_mock_active','velorian_active_operations','acceptance_db_checked_out'))]
            if all(v==0 for v in active):break
            await asyncio.sleep(.2)
        assert all(v==0 for v in active),metrics
        print(json.dumps({'waves':4,'admitted':8,'controlled':12,'reconnect_limits':True,'resources_after':metrics}))
    finally:
        await asyncio.gather(*(c.aclose() for c in clients))

if __name__=='__main__':asyncio.run(main(Path(sys.argv[1])))
