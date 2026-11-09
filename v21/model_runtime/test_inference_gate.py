"""Concurrency invariants independent of a GPU or generated answer."""
import asyncio
import threading
import time
import pytest
from inference_gate import GenerationGate, QueueFull, QueueWaitTimeout, ClientGone


async def pending(gate, number):
    for _ in range(200):
        if gate.snapshot()['pending'] == number:
            return
        await asyncio.sleep(.005)
    raise AssertionError('Waiter did not reach the queue')


def test_fifo_excludes_parallel_workers_and_does_not_starve_oldest():
    async def run():
        gate=GenerationGate();first,_=await gate.acquire();order=[]
        async def waiter(i):
            slot,wait=await gate.acquire();assert gate.snapshot()['active']==1
            order.append(i);await asyncio.sleep(.01);gate.release(slot)
        tasks=[]
        for i in range(4):
            tasks.append(asyncio.create_task(waiter(i)));await pending(gate,i+1)
        gate.release(first);await asyncio.gather(*tasks)
        assert order==[0,1,2,3] and gate.snapshot()=={'active':0,'pending':0}
    asyncio.run(run())


def test_overflow_is_bounded_and_owner_cannot_be_released_by_waiter():
    async def run():
        gate=GenerationGate(max_pending=1);owner,_=await gate.acquire()
        queued=asyncio.create_task(gate.acquire());await pending(gate,1)
        with pytest.raises(QueueFull):await gate.acquire()
        with pytest.raises(RuntimeError):gate.release('not-the-owner')
        assert gate.snapshot()=={'active':1,'pending':1}
        gate.release(owner);slot,_=await queued;gate.release(slot)
        with pytest.raises(RuntimeError):gate.release(slot)
    asyncio.run(run())


def test_timeout_removes_waiter_but_never_releases_running_work():
    async def run():
        gate=GenerationGate(wait_seconds=.06);owner,_=await gate.acquire()
        with pytest.raises(QueueWaitTimeout):await gate.acquire()
        assert gate.snapshot()=={'active':1,'pending':0}
        gate.release(owner);slot,_=await gate.acquire();gate.release(slot)
    asyncio.run(run())


@pytest.mark.parametrize('client_disconnect',[False,True])
def test_cancelled_waiter_leaves_next_request_usable(client_disconnect):
    async def run():
        gate=GenerationGate();owner,_=await gate.acquire();gone=False
        async def disconnected():return gone
        queued=asyncio.create_task(gate.acquire(disconnected));await pending(gate,1)
        if client_disconnect:
            gone=True
            with pytest.raises(ClientGone):await queued
        else:
            queued.cancel()
            with pytest.raises(asyncio.CancelledError):await queued
        assert gate.snapshot()=={'active':1,'pending':0}
        gate.release(owner);slot,_=await gate.acquire();gate.release(slot)
    asyncio.run(run())


def test_worker_finish_not_http_cancel_releases_slot():
    async def run():
        gate=GenerationGate();owner,_=await gate.acquire();finish=threading.Event()
        def gpu_worker():finish.wait(2);gate.release(owner)
        worker=threading.Thread(target=gpu_worker);worker.start()
        queued=asyncio.create_task(gate.acquire());await pending(gate,1)
        # A disconnected streaming consumer may stop receiving while the GPU
        # operation is still running. No HTTP-side release is permissible.
        await asyncio.sleep(.02);assert not queued.done()
        finish.set();slot,_=await queued;worker.join();gate.release(slot)
        assert gate.snapshot()=={'active':0,'pending':0}
    asyncio.run(run())


def test_readiness_coroutine_remains_responsive_while_queue_is_waiting():
    async def run():
        gate=GenerationGate();owner,_=await gate.acquire()
        task=asyncio.create_task(gate.acquire());await pending(gate,1)
        async def readiness():await asyncio.sleep(0);return 'ready'
        assert await asyncio.wait_for(readiness(),.1)=='ready'
        gate.release(owner);slot,_=await task;gate.release(slot)
    asyncio.run(run())


@pytest.mark.parametrize('cap,timeout',[(0,1),(17,1),(1,0),(1,301)])
def test_invalid_policy_is_not_silently_accepted(cap,timeout):
    with pytest.raises(ValueError):GenerationGate(cap,timeout)
