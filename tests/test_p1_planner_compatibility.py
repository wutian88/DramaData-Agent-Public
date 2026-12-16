import pytest
from agent.planner import parse_question

@pytest.mark.parametrize('q,metric,dimension',[
 ('按渠道查看上周新增用户','new_users','install_channel'),
 ('按渠道统计2026-01-05的DAU','dau','install_channel'),
 ('按渠道拆分2026-01-05的新增用户','new_users','install_channel'),
 ('按天看2026-01-01到2026-01-07的DAU','dau','dt'),
 ('按计划看2026-01-05的广告花费','ad_spend','install_campaign'),
 ('请按渠道对比近7天的新增用户','new_users','install_channel'),
 ('按每天看DAU','dau','dt'),
 ('按日期查看play_count','play_count','dt'),
 ('ctr按install_channel统计','ctr','install_channel'),
])
def test_known_axis_prefix_does_not_swallow_rest_of_sentence(q,metric,dimension):
 p=parse_question(q,'2026-01-14')
 assert p['metric']==metric and p['dimension']==dimension

@pytest.mark.parametrize('q',['play_count按月','play_count按剧集','play_count按渠道和计划','play_count按渠道、城市','play_count按channelcity','play_count按城市'])
def test_invalid_axis_has_typed_error(q):
 from agent.planner import UnsupportedDimension
 with pytest.raises(UnsupportedDimension):parse_question(q,'2026-01-14')

def test_invalid_axis_clarification_is_not_a_date_error(tmp_path):
 from warehouse.engine import Warehouse
 from agent.auth import Principal
 from agent.engine import ask
 w=Warehouse(tmp_path,storage='local');w.build()
 a=ask('play_count按城市',Principal('test','admin'),w)
 assert a['behavior']=='clarify' and '维度' in a['answer'] and '日期范围' not in a['answer']


@pytest.mark.parametrize('verb',['细分','展开','来看看','划分','分别看','帮我看','算一下','分析','输出','列出','查一下','观察'])
def test_axis_prefix_accepts_open_natural_query_continuation(verb):
 p=parse_question('按渠道'+verb+'2026-01-05的DAU','2026-01-14')
 assert p['metric']=='dau' and p['dimension']=='install_channel'

@pytest.mark.parametrize('q',['play_count按渠道的计划','play_count按渠道每天的统计','play_count按渠道与城市','play_count按渠道及user_id','play_count按渠道或计划','play_count按渠道+user_id','play_count按渠道;SELECT'])
def test_axis_continuation_does_not_hide_second_dimension(q):
 from agent.planner import UnsupportedDimension
 with pytest.raises(UnsupportedDimension):parse_question(q,'2026-01-14')
