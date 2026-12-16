"""Opt-in native HDFS row/byte limit and recovery acceptance cases."""
import os
from pathlib import Path
import pytest
from warehouse.engine import Warehouse
from warehouse.spark_backend import SparkQueryError

pytestmark=pytest.mark.skipif(os.getenv('RUN_HDFS_TESTS')!='1',reason='requires the live HDFS acceptance gate')

@pytest.mark.parametrize('sql,max_rows,max_bytes,error',[
    ('SELECT user_id FROM dwd_users LIMIT 2',1,1000000,'Result row limit exceeded'),
    ('SELECT COUNT(*) AS n FROM dwd_users',100,1,'Result byte limit exceeded'),
])
def test_native_result_limit_rejects_then_reader_recovers(sql,max_rows,max_bytes,error):
    warehouse=Warehouse(Path(os.getenv('WAREHOUSE_ROOT','data/warehouse')),storage='hdfs')
    assert warehouse.current_batch(),'Run the HDFS smoke pipeline first'
    assert warehouse.query('SELECT COUNT(*) AS n FROM dwd_users',timeout=30)[0]['n']>1
    with pytest.raises(SparkQueryError,match=error):
        warehouse.query(sql,timeout=30,max_rows=max_rows,max_bytes=max_bytes)
    assert warehouse.query('SELECT COUNT(*) AS n FROM dwd_users',timeout=30)[0]['n']>1
