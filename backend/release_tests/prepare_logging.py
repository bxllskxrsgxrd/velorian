"""Extend the existing disposable release stand with LOG.7 observers and stress limits."""
import argparse
from pathlib import Path
from prepare import main as prepare


def main(root,revision):
    prepare(root)
    root=Path(root).resolve()
    env=root/'test.env'
    env.write_text(env.read_text().replace('APP_REVISION=pr61-candidate','APP_REVISION='+revision)+
        '\nOBSERVABILITY_LOG_MAX_BYTES=16384\nOBSERVABILITY_LOG_BACKUP_COUNT=40\nOBSERVABILITY_LOG_QUOTA_BYTES=262144\nOBSERVABILITY_MAINTENANCE_INTERVAL_SECONDS=1\nOBSERVABILITY_LOG_ROTATION_SECONDS=1\n')
    observer=Path(__file__).with_name('logging_fixture.py').resolve()
    override=root/'override.yaml'
    override.write_text(override.read_text().replace('/app/release_seed.py:ro',
        '/app/release_seed.py:ro\n      - '+str(observer)+':/app/logging_fixture.py:ro').replace('uvicorn, release_fixture:app','uvicorn, logging_fixture:app'))


if __name__=='__main__':
    parser=argparse.ArgumentParser();parser.add_argument('root',type=Path);parser.add_argument('--revision',default='log7-candidate')
    args=parser.parse_args();main(args.root,args.revision)
