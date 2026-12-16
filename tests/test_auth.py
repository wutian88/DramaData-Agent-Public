import hashlib
import json
import pytest
from agent.auth import authenticate, Principal, allowed_metric, visible_tables

def test_auth_fail_closed_unknown_roles_and_empty_credentials():
    for token in ['',None,123,'demo-admin ','x'*4097]:
        with pytest.raises(ValueError): authenticate(token)
    assert visible_tables(Principal('x','root'))=={}
    assert not allowed_metric(Principal('x','root'),'dau')

def test_visible_policy_isolated_from_callers():
    tables=visible_tables(Principal('x','content'))
    tables.clear()
    assert 'dwd_activity' in visible_tables(Principal('x','content'))

def test_configured_hashed_credentials_replace_demo(tmp_path,monkeypatch):
    path=tmp_path/'auth.json'
    path.write_text(json.dumps({'credentials':[{'sha256':hashlib.sha256(b'secret').hexdigest(),'user_id':'alice','role':'ads'}]}))
    monkeypatch.setenv('DRAMA_AUTH_CONFIG',str(path))
    assert authenticate('secret')==Principal('alice','ads')
    with pytest.raises(ValueError): authenticate('demo-admin')

def test_invalid_config_fails_closed(tmp_path,monkeypatch):
    path=tmp_path/'auth.json'
    path.write_text(json.dumps({'credentials':[{'sha256':'broken','user_id':'alice','role':'root'}]}))
    monkeypatch.setenv('DRAMA_AUTH_CONFIG',str(path))
    with pytest.raises(ValueError): authenticate('demo-admin')

@pytest.mark.parametrize('text',['not-json','{"credentials":[]}',json.dumps({'credentials':[{'sha256':'g'*64,'user_id':'a','role':'ads'}]}),json.dumps({'credentials':[{'sha256':'0'*64,'user_id':'a','role':'unknown'}]}),json.dumps({'credentials':[{'sha256':'0'*64,'user_id':'a','role':'ads'}]*2})])
def test_invalid_auth_config_fails_during_service_startup(text,tmp_path,monkeypatch):
    from agent.api import create_app
    config=tmp_path/'auth.json';config.write_text(text)
    monkeypatch.setenv('DRAMA_AUTH_CONFIG',str(config))
    with pytest.raises(ValueError,match='authentication configuration'):create_app(root=tmp_path/'service',storage='local')
