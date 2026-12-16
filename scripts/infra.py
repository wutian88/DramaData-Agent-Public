"""Prefetch separately; startup and acceptance never download or build images."""
from pathlib import Path
import argparse
import os
import subprocess
from scripts.processes import run_bounded

ROOT=Path(__file__).resolve().parents[1]
# Leave time for the Docker client to report a failed wait before the 600s gate deadline.
COMPOSE_WAIT_SECONDS = 510
UP_TIMEOUT_SECONDS = COMPOSE_WAIT_SECONDS + 45


def compose_commands(command):
    prefix=['docker','compose','--progress','plain','--env-file',str(ROOT/'.env'),'-f',str(ROOT/'infra/docker-compose.yml')]
    if command=='pull':
        return [prefix+['pull','namenode','datanode','postgres'],prefix+['build','spark','metastore']]
    if command=='up':
        return [prefix+['up','-d','--no-build','--pull','never','--wait','--wait-timeout',str(COMPOSE_WAIT_SECONDS)]]
    if command=='down':
        return [prefix+['down']]
    raise ValueError('Use pull/up/down')


def main():
    parser=argparse.ArgumentParser();parser.add_argument('command',choices=['pull','up','down']);args=parser.parse_args()
    try:
        code=subprocess.run(['docker','info','--format','{{.ServerVersion}}'],timeout=15).returncode
    except subprocess.TimeoutExpired:
        raise SystemExit('Docker engine unresponsive; no HDFS success claim')
    if code:raise SystemExit(code)
    if args.command == 'pull':
        timeout = int(os.getenv('PREFETCH_TIMEOUT_SECONDS', '7200'))
    elif args.command == 'up':
        timeout = UP_TIMEOUT_SECONDS
    else:
        timeout = 300
    for command in compose_commands(args.command):
        print('$ '+subprocess.list2cmdline(command),flush=True)
        code=run_bounded(command,cwd=ROOT,timeout=timeout)
        if code:
            if args.command=='up':print('Startup failed. If images are missing, run make pull first; up never downloads.',flush=True)
            raise SystemExit(code)

if __name__=='__main__':main()
