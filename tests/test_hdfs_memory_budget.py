"""Bound Hadoop daemon + simultaneous admin/health CLI heaps below cgroup RAM."""
from pathlib import Path
import re,yaml

def test_namenode_has_room_for_daemon_and_two_cli_jvms():
 spec=yaml.safe_load((Path(__file__).parents[1]/'infra/docker-compose.yml').read_text(encoding='utf-8'))['services']['namenode']
 env=spec['environment']
 cli=int(env.get('HADOOP_HEAPSIZE_MAX','0'))
 match=re.search(r'-Xmx(\d+)m',env.get('HDFS_NAMENODE_OPTS',''))
 assert cli>0 and match,'Explicit CLI/daemon heap caps required; container default can OOM under concurrent chown+healthcheck'
 daemon=int(match[1]);limit=spec['mem_limit'].lower()
 mib=int(limit[:-1])*(1024 if limit.endswith('g') else 1)
 assert mib>=daemon+2*cli+384,'Insufficient daemon + two CLI JVM heaps + native/metaspace margin'
 assert 'namenode:/hadoop/dfs/name' in spec['volumes']
