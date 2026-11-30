"""Cross-language HTTP contract runner. Only used against loopback fixture."""
import sys
from umanaged_agents import Client, APIStatusError, CursorLoop
c = Client(base_url=sys.argv[1], api_key='fixture-key', timeout=1, max_retries=2)
mode=sys.argv[2]
k={'extra_headers':{'Idempotency-Key':'fixed-key'}}
if mode=='core':
    assert c.models.list().data[0].id=='model'
    c.environments.list();c.environments.retrieve('env');c.skills.list();c.skills.retrieve('skill');c.skills.versions.list('skill');c.skills.versions.retrieve('skill','v_123')
    a=c.agents.create(name='demo',model={'id':'model'},tools=[{'type':'mvpp_toolset_v2'}],**k)
    assert a.version==1
    c.agents.list();c.agents.retrieve(a.id,version=1);c.agents.versions.list(a.id);c.agents.update(a.id,version=1,system=None,**k)
    c.mcp_servers.list();c.mcp_presets.list();c.mcp.probe(url='https://example.com/mcp',**k)
    c.vaults.create(name='demo',**k);c.vaults.list();c.vaults.retrieve('vault');c.vaults.credentials.create('vault',display_name='demo',mcp_server_url='https://example.com/mcp',auth={'type':'static_bearer','token':'fake-fixture-secret'},**k);c.vaults.credentials.list('vault');c.vaults.credentials.update('vault','cred',display_name='renamed',**k);c.vaults.credentials.delete('vault','cred');c.vaults.delete('vault')
    c.sessions.create(agent={'type':'agent','id':a.id,'version':a.version},environment_id='env',model={'id':'model'},vault_ids=[],**k);c.sessions.list(agent_id=a.id);c.sessions.retrieve('session');c.sessions.usage('session');c.sessions.trace_links('session');c.sessions.observability('session')
    c.files.upload(file=('测试.csv',b'a,b\n1,2\n'),expires_in_seconds=60,**k)
    assert c.files.download('file').content==b'\x00\xffA'
    c.files.retrieve_metadata('file');c.files.list();c.sessions.resources.add('session',type='file',file_id='file',mount_path='/测试.csv',**k);c.sessions.resources.list('session');assert c.sessions.close('session',idempotency_key='close-key',timeout=1).status=='closed'
elif mode in ('completed','requires_action','failed','cancelled','timeout','terminated'):
    with c.sessions.turns.start('session') as turn:
        turn.send('计算55',idempotency_key='fixed-key')
        if mode=='timeout':turn.attach(turn.input_event_id)
        r=turn.wait(timeout=.15 if mode=='timeout' else 1)
        assert r.status==mode,(r.status,mode)
        if mode=='completed':assert r.answer=='结果55'
        if mode=='requires_action':assert len(r.pending_functions)==1
elif mode=='retry':
    c.models.list();c.agents.create(name='retry',model={'id':'model'},**k)
    try:c.agents.update('a',system='no-key');raise AssertionError('unkeyed')
    except APIStatusError as e:assert e.status_code==503
    try:c.agents.retrieve('forbidden');raise AssertionError('missing')
    except APIStatusError as e:assert e.code=='PERMISSION_DENIED' and e.request_id=='req-fixture'
    try:c.environments.retrieve('redirect');raise AssertionError('redirect')
    except APIStatusError as e:assert e.status_code==302
elif mode=='loop':
    for files in (False,True):
        try:list(c.files.list() if files else c.agents.list());raise AssertionError('loop')
        except CursorLoop:pass
elif mode=='stream':
    with c.sessions.events.stream('session') as stream:
        assert stream.get(timeout=1).content[0].text=='中文55'
else:raise AssertionError('mode')
print('{"ok":true}')
