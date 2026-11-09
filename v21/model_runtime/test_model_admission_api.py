"""ASGI fault tests use controlled inference, not a claimed neural benchmark."""
import asyncio
import json
import threading
import time
import httpx
import pytest
import serve_model as server
from inference_gate import GenerationGate


class Tensor:
    shape=(1,4)
    def to(self,device):return self
    def __getitem__(self,index):return self


class Tokenizer:
    eos_token_id=0
    def apply_chat_template(self,*args,**kwargs):return 'fixture'
    def __call__(self,*args,**kwargs):return {'input_ids':Tensor(),'attention_mask':Tensor()}
    def decode(self,*args,**kwargs):return 'ok'


class Result(Tensor):
    shape=(1,6)


class Model:
    def __init__(self):self.calls=0;self.active=0;self.peak=0;self.callback=None
    def generate(self,**kwargs):
        self.calls+=1;self.active+=1;self.peak=max(self.peak,self.active)
        try:
            if self.callback:self.callback(kwargs)
            if kwargs.get('streamer'):kwargs['streamer'].on_finalized_text('ok',stream_end=True)
            return Result()
        finally:self.active-=1


@pytest.fixture
def setup(monkeypatch,tmp_path):
    model=Model();monkeypatch.setattr(server,'OUT',tmp_path)
    monkeypatch.setattr(server,'tokenizer',Tokenizer());monkeypatch.setattr(server,'model',model)
    monkeypatch.setattr(server,'gate',GenerationGate())
    for name in ['reset_peak_memory_stats','synchronize']:monkeypatch.setattr(server.torch.cuda,name,lambda:None)
    for name in ['max_memory_allocated','max_memory_reserved']:monkeypatch.setattr(server.torch.cuda,name,lambda:0)
    return model,tmp_path


def client():
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app),base_url='http://isolated-asgi',headers={'Authorization':'Bearer '+server.API_KEY},timeout=5)


async def wait_until(predicate):
    for _ in range(400):
        if predicate():return
        await asyncio.sleep(.005)
    raise AssertionError('Expected observable state did not arrive')


def body(stream=False):return {'messages':[{'role':'user','content':'fixture question'}],'max_tokens':8,'stream':stream,'stream_options':{'include_usage':True}}


def test_two_real_http_routes_queue_and_readiness_remains_responsive(setup):
    model,_=setup;finish=threading.Event();model.callback=lambda kw:finish.wait(2)
    async def run():
        async with client() as c:
            first=asyncio.create_task(c.post('/v1/chat/completions',json=body()))
            await wait_until(lambda:model.active==1)
            second=asyncio.create_task(c.post('/v1/chat/completions',json=body(True)))
            await wait_until(lambda:server.gate.snapshot()['pending']==1)
            response=await asyncio.wait_for(c.get('/v1/models'),.5)
            assert response.status_code==200 and response.json()['local_admission']=={'active':1,'pending':1}
            finish.set();a,b=await asyncio.gather(first,second)
            assert a.status_code==b.status_code==200 and a.json()['choices'][0]['message']['content']=='ok'
            assert 'data: [DONE]' in b.text and '"total_tokens": 6' in b.text
            assert model.calls==2 and model.peak==1 and server.gate.snapshot()=={'active':0,'pending':0}
    try:asyncio.run(run())
    finally:finish.set()


def test_api_queue_full_timeout_and_subsequent_recovery(setup):
    model,_=setup;server.gate=GenerationGate(max_pending=1,wait_seconds=.08)
    async def run():
        slot,_=await server.gate.acquire()
        async with client() as c:
            queued=asyncio.create_task(c.post('/v1/chat/completions',json=body()))
            await wait_until(lambda:server.gate.snapshot()['pending']==1)
            full=await c.post('/v1/chat/completions',json=body())
            assert full.status_code==503 and full.headers['Retry-After']=='1' and 'full' in full.text
            expired=await queued;assert expired.status_code==503 and 'timed out' in expired.text
            assert model.calls==0 and server.gate.snapshot()=={'active':1,'pending':0}
            server.gate.release(slot)
            assert (await c.post('/v1/chat/completions',json=body())).status_code==200
    asyncio.run(run())


@pytest.mark.parametrize('stream',[False,True])
def test_generation_error_is_not_a_success_and_next_request_works(setup,stream):
    model,_=setup
    def fail(kwargs):raise RuntimeError('controlled isolated failure')
    model.callback=fail
    async def run():
        async with client() as c:
            bad=await c.post('/v1/chat/completions',json=body(stream))
            if stream:
                assert 'local_inference_error' in bad.text
                assert '"finish_reason": "stop"' not in bad.text and '"finish_reason": "length"' not in bad.text
                assert 'data: [DONE]' in bad.text
            else:assert bad.status_code==500
            assert server.gate.snapshot()=={'active':0,'pending':0}
            model.callback=None;assert (await c.post('/v1/chat/completions',json=body())).status_code==200
    asyncio.run(run())


@pytest.mark.parametrize('stream',[False,True])
def test_active_http_cancellation_stops_worker_before_next_generation(setup,stream):
    model,path=setup;cancel_observed=threading.Event();allow_finish=threading.Event()
    def active(kwargs):
        deadline=time.monotonic()+3
        while not kwargs['stopping_criteria'][0].event.is_set():
            if time.monotonic()>deadline:raise AssertionError('Worker did not observe cancellation')
            time.sleep(.005)
        cancel_observed.set();allow_finish.wait(2)
    model.callback=active
    async def run():
        async with client() as c:
            task=asyncio.create_task(c.post('/v1/chat/completions',json=body(stream)))
            await wait_until(lambda:model.active==1);task.cancel()
            with pytest.raises(asyncio.CancelledError):await task
            await wait_until(cancel_observed.is_set)
            assert server.gate.snapshot()['active']==1
            model.callback=None
            following=asyncio.create_task(c.post('/v1/chat/completions',json=body()))
            await wait_until(lambda:server.gate.snapshot()['pending']==1)
            assert not following.done() and model.calls==1
            allow_finish.set();assert (await following).status_code==200
            assert model.peak==1
            traces=[json.loads(v) for v in (path/'model_requests.jsonl').read_text().splitlines()]
            assert traces[0]['cancelled'] is True and traces[1]['cancelled'] is False
    try:asyncio.run(run())
    finally:allow_finish.set()


def test_trace_write_failure_releases_slot_but_returns_failure(setup,monkeypatch):
    original=server.save_trace
    def fail(record):raise OSError('controlled disk failure')
    monkeypatch.setattr(server,'save_trace',fail)
    async def run():
        async with client() as c:
            bad=await c.post('/v1/chat/completions',json=body());assert bad.status_code==500
            assert server.gate.snapshot()=={'active':0,'pending':0}
            monkeypatch.setattr(server,'save_trace',original)
            assert (await c.post('/v1/chat/completions',json=body())).status_code==200
    asyncio.run(run())


def test_cuda_transfer_failure_does_not_leak_slot(setup,monkeypatch):
    original=Tensor.to
    def fail(*args):raise RuntimeError('controlled transfer failure')
    monkeypatch.setattr(Tensor,'to',fail)
    async def run():
        async with client() as c:
            assert (await c.post('/v1/chat/completions',json=body())).status_code==500
            assert server.gate.snapshot()=={'active':0,'pending':0}
            monkeypatch.setattr(Tensor,'to',original)
            assert (await c.post('/v1/chat/completions',json=body())).status_code==200
    asyncio.run(run())


@pytest.mark.parametrize('event',['started','finished'])
def test_admission_audit_failure_does_not_leak_slot(setup,monkeypatch,event):
    original=server.admission_event
    def fail(rid,kind,**extra):
        if kind==event:raise OSError('controlled admission audit failure')
        return original(rid,kind,**extra)
    monkeypatch.setattr(server,'admission_event',fail)
    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=server.app,raise_app_exceptions=False),base_url='http://isolated-asgi',headers={'Authorization':'Bearer '+server.API_KEY}) as c:
            assert (await c.post('/v1/chat/completions',json=body())).status_code==500
            assert server.gate.snapshot()=={'active':0,'pending':0}
            monkeypatch.setattr(server,'admission_event',original)
            assert (await c.post('/v1/chat/completions',json=body())).status_code==200
    asyncio.run(run())


def test_cancelled_queued_http_request_never_runs_generation(setup):
    model,_=setup
    async def run():
        slot,_=await server.gate.acquire()
        async with client() as c:
            task=asyncio.create_task(c.post('/v1/chat/completions',json=body()))
            await wait_until(lambda:server.gate.snapshot()['pending']==1);task.cancel()
            with pytest.raises(asyncio.CancelledError):await task
            assert model.calls==0 and server.gate.snapshot()=={'active':1,'pending':0}
            server.gate.release(slot);assert (await c.post('/v1/chat/completions',json=body())).status_code==200
    asyncio.run(run())


@pytest.mark.parametrize('tokens',[0,-1,True,'bad'])
def test_bad_request_never_acquires_gpu(setup,tokens):
    model,_=setup
    async def run():
        async with client() as c:
            request=body();request['max_tokens']=tokens
            assert (await c.post('/v1/chat/completions',json=request)).status_code==400
            assert model.calls==0 and server.gate.snapshot()=={'active':0,'pending':0}
    asyncio.run(run())
