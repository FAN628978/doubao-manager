import asyncio
import json
import socket
import sqlite3
import time

import httpx
import pytest
from fastapi import HTTPException

from doubao_manager import hub_agent
from doubao_manager.hub_control import HubControl, Settings, allow_auto_return


def test_public_https_reuses_journal_and_keeps_credential_on_hub(tmp_path):
    ctl = HubControl(tmp_path)
    address = "http://8.137.114.109:6001/doubao-hub"
    hub_agent.write_json(ctl.path, {"hub_url": address})
    cfg = ctl.merged(Settings(hub_url=address))
    assert cfg["hub_url"] == address.replace("http:", "https:")
    journal = hub_agent.journal_path(cfg, ctl.root)
    assert journal == ctl.root / "agent.sqlite3"

    async def run():
        async with httpx.AsyncClient(base_url=cfg["hub_url"]) as hub, httpx.AsyncClient() as local:
            for _ in range(2):
                agent = hub_agent.Agent(hub, local, journal, "public-test")
                agent.store.close()
                headers = ctl.saved_node_headers(cfg)
                assert len(headers["X-Node-Credential"]) == 64
                assert hub.headers["X-Node-Credential"] == headers["X-Node-Credential"]
                assert "X-Node-Credential" not in local.headers
                assert headers["X-Node-Credential"] not in json.dumps(ctl.status())
    asyncio.run(run())


@pytest.mark.parametrize("status", [200, 409, 410])
def test_probe_checks_existing_node_without_registering_or_claiming(tmp_path, monkeypatch, status):
    ctl = HubControl(tmp_path)
    opts = Settings(hub_url="http://hub")
    hub_agent.write_json(ctl.path, opts.model_dump())
    instance = "a" * 32
    calls = []

    def endpoint(request):
        calls.append((request.method, request.url.path))
        if request.url.path == "/health":
            return httpx.Response(200, json={"service": "doubao-hub"})
        if request.url.path == "/agent/connection-test":
            return httpx.Response(200, json={"ok": True})
        assert request.headers["X-Node-Instance"] == instance
        return httpx.Response(status, json=[] if status == 200 else {"detail": "请先发送节点注册心跳"})

    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(endpoint), **kw))
    assert not asyncio.run(ctl.test(opts))["node_verified"]
    with sqlite3.connect(ctl.root / "agent.sqlite3") as conn:
        conn.execute("CREATE TABLE journal(k TEXT PRIMARY KEY,v TEXT)")
        conn.execute("INSERT INTO journal VALUES('instance',?)", (json.dumps(instance),))
    calls.clear()
    if status == 410:
        with pytest.raises(HTTPException) as error:
            asyncio.run(ctl.connect(opts))
        assert error.value.status_code == 410 and "已删除" in error.value.detail
        assert "command_id" not in hub_agent.read_json(ctl.path)
    else:
        assert asyncio.run(ctl.test(opts))["node_verified"] == (status == 200)
    assert calls == [("GET", "/health"), ("GET", "/agent/connection-test"), ("GET", "/agent/work")]


@pytest.mark.parametrize(("code", "state"), [(410, "removed"), (423, "pending_approval")])
def test_heartbeat_access_state(tmp_path, monkeypatch, code, state):
    path = tmp_path / "agent.json"
    hub_agent.write_json(path, {"hub_url": "http://hub"})
    ticks = []
    states = []

    async def tick(self):
        ticks.append(True)
        request = httpx.Request("POST", "http://hub/agent/heartbeat")
        httpx.Response(code, request=request).raise_for_status()

    async def sleep(_):
        runtime = hub_agent.read_json(tmp_path / "agent-runtime.json")
        states.append(runtime["state"])
        assert str(code) in runtime["error"]
        if len(states) == 2:
            raise asyncio.CancelledError()

    monkeypatch.setattr(hub_agent.Agent, "tick", tick)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(asyncio.CancelledError):
        asyncio.run(hub_agent.controlled_run(path))
    assert states == [state, state] and len(ticks) == 1


@pytest.mark.parametrize("status", [200, 403, 404])
def test_reapply_uses_saved_instance_and_only_connects_after_ack(tmp_path, monkeypatch, status):
    ctl = HubControl(tmp_path)
    opts = Settings(hub_url="http://hub", name="电脑")
    hub_agent.write_json(ctl.path, opts.model_dump())
    original = dict(instance="a"*32, **{"submit:job_1": "accepted"})
    with sqlite3.connect(ctl.root / "agent.sqlite3") as conn:
        conn.execute("CREATE TABLE journal(k TEXT PRIMARY KEY,v TEXT)")
        conn.executemany("INSERT INTO journal VALUES(?,?)", ((k,json.dumps(v)) for k,v in original.items()))
    calls = []
    def endpoint(request):
        calls.append(request.url.path)
        assert request.headers["X-Node-Instance"] == original["instance"]
        assert json.loads(request.content) == {"name": opts.name}
        return httpx.Response(status, json={"state": "pending_approval", "detail": "申请已被拒绝"})
    client = httpx.AsyncClient
    monkeypatch.setattr(httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(endpoint), **kw))
    with pytest.raises(HTTPException) as target:
        asyncio.run(ctl.reapply(Settings(hub_url="http://other")))
    assert target.value.status_code == 409 and not calls
    if status == 200:
        result = asyncio.run(ctl.reapply(opts))
        assert result["application_state"] == "pending_approval"
        assert hub_agent.read_json(ctl.path)["command"] == "connect"
    else:
        with pytest.raises(HTTPException) as refused:
            asyncio.run(ctl.reapply(opts))
        assert refused.value.status_code == (502 if status == 404 else status)
        assert "command" not in hub_agent.read_json(ctl.path)
    assert calls == ["/agent/reapply"]
    with sqlite3.connect(ctl.root / "agent.sqlite3") as conn:
        assert {k:json.loads(v) for k,v in conn.execute("SELECT k,v FROM journal")} == original


def test_keyless_probe_and_settings_preserve_instance(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUBAO_HUB_AGENT_DIR",str(tmp_path))
    ctl = HubControl(tmp_path)
    old = dict(hub="http://localhost:8770",key="node-secret",name="Old",ssh_target="lzg",local_key="local")
    hub_agent.write_json(ctl.path,old)
    verified = []
    async def probe(cfg):
        verified.append(cfg["hub_url"])
    monkeypatch.setattr(ctl,"probe",probe)
    monkeypatch.setattr(ctl,"start",lambda:None)
    opts = Settings(hub=old["hub"],auto_accept=False)
    asyncio.run(ctl.test(opts))
    assert hub_agent.read_json(ctl.path)==old
    data = asyncio.run(ctl.connect(opts))
    assert data["name"]==socket.gethostname() and data["state"]=="connecting"
    assert "key" not in data and "secret" not in json.dumps(data) and "local_key" not in data
    saved = hub_agent.read_json(ctl.path)
    assert saved["hub_url"]==old["hub"] and "hub" not in saved
    assert "key" not in saved and "ssh_target" not in saved and saved["local_key"]=="local"
    assert not saved["auto_accept"]
    assert verified==[old["hub"],old["hub"]]
    assert hub_agent.journal_path(saved,tmp_path)==tmp_path/"agent.sqlite3"
    for url in ["http://100.64.1.2:9011","http://192.168.2.1:8812","https://example.org:91/path","http://example.org"]:
        candidate=Settings(hub_url=url)
        assert ctl.merged(candidate)["hub_url"]==url
        assert hub_agent.journal_path(ctl.merged(candidate),tmp_path)!=tmp_path/"agent.sqlite3"
    hb = time.time()
    hub_agent.write_json(tmp_path/"agent-runtime.json",dict(state="connected",updated=hb,last_heartbeat=hb,command=saved["command_id"]))
    assert ctl.status()["state"]=="connected"
    asyncio.run(ctl.disconnect())
    assert ctl.status()["state"]=="disconnecting"
    assert ctl.status()["last_heartbeat"]==hb


def test_corrupt_runtime_json_does_not_break_status(tmp_path):
    ctl = HubControl(tmp_path)
    hub_agent.write_json(ctl.path, {"hub_url": "http://hub"})
    (tmp_path / "agent-runtime.json").write_text('{"state":"connected"', encoding="utf-8")

    status = ctl.status()

    assert status["state"] == "disconnected"
    assert status["last_heartbeat"] is None


def test_corrupt_runtime_json_is_replaced_when_agent_runs_once(tmp_path):
    path = tmp_path / "agent.json"
    hub_agent.write_json(path, {"hub_url": "http://hub", "auto_connect": False})
    (tmp_path / "agent-runtime.json").write_text('{"state":"connected"', encoding="utf-8")

    asyncio.run(hub_agent.controlled_run(path, once=True))

    assert hub_agent.read_json(tmp_path / "agent-runtime.json")["state"] == "disconnected"


def test_auto_accept_can_be_set_before_hub_setup_and_survives_modal_save(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUBAO_HUB_AGENT_DIR", str(tmp_path))
    ctl = HubControl(tmp_path)
    asyncio.run(ctl.set_auto_accept(False))
    assert hub_agent.read_json(ctl.path) == {"auto_accept": False}
    saved = asyncio.run(ctl.save(Settings(hub_url="http://hub", auto_return=False)))
    assert not saved["auto_accept"]
    before = hub_agent.read_json(ctl.path)
    asyncio.run(ctl.set_auto_accept(True))
    assert hub_agent.read_json(ctl.path) == {**before, "auto_accept": True}


def test_switches_gate_only_hub_work(tmp_path,monkeypatch):
    monkeypatch.setenv("DOUBAO_HUB_AGENT_DIR",str(tmp_path))
    def local(r):
        data = {"/api/accounts":[], "/api/settings/task-acceptance":{"accepting_tasks":True},
                "/api/settings/processing-limit":{"processing_limit":1,"active_processing":0},
                "/api/stats":{"processing_running":0,"pending":0}}
        return httpx.Response(200,json=data.get(r.url.path,{}))
    calls = []
    def remote(r):
        calls.append(r.url.path)
        if r.url.path == "/agent/heartbeat":
            assert not json.loads(r.content)["accepting"]
            return httpx.Response(200,json={"paused":False})
        return httpx.Response(200,json=[])
    async def run():
        async with httpx.AsyncClient(base_url="http://hub",transport=httpx.MockTransport(remote)) as h:
            async with httpx.AsyncClient(base_url="http://local",transport=httpx.MockTransport(local)) as l:
                a = hub_agent.Agent(h,l,tmp_path/"agent.sqlite3","PC")
                a.put("idem:job_1","idem-1")
                a.put("callback:job_1",hub_agent.callback_digest("http://myh3.example:9000/result/1","issued"))
                a.auto_accept=False
                await a.tick()
                assert calls==["/agent/heartbeat","/agent/work"]
                a.auto_return=False
                await a.delivery("job_1","/job",{"result_push_url":"configured","delivery_state":"held"},"downloaded")
                assert a.get("upload:job_1") is None
                a.auto_return=True
                await a.delivery("job_1","/job",{"result_push_url":"configured","delivery_state":"held"},"downloaded")
                assert a.get("upload:job_1")
                a.store.close()
    asyncio.run(run())
    hub_agent.write_json(tmp_path/"agent.json",{"auto_return":False})
    assert not allow_auto_return(tmp_path,"job_1","idem-1")
    assert allow_auto_return(tmp_path,"job_1","unrelated")
    assert allow_auto_return(tmp_path,"job_2","idem-2")
    from doubao_manager.hub_control import authorized_callback_url, inherit_callback
    callback = "http://myh3.example:9000/result/1"
    inherit_callback(tmp_path, "job_1", "job_3", callback, "issued")
    assert authorized_callback_url(tmp_path, "job_3", callback, "issued") == callback
    assert not allow_auto_return(tmp_path, "job_3", None, callback, "issued")
    assert authorized_callback_url(tmp_path, "job_1", callback, "issued") == callback
    assert not authorized_callback_url(tmp_path, "job_1", callback, "wrong")
    assert not authorized_callback_url(tmp_path, "job_1", "http://other.example:9000/result/1", "issued")


def test_worker_upload_uses_configured_center_and_its_job_authorization(tmp_path):
    from doubao_manager.hub_control import authorized_callback_url

    ctl = HubControl(tmp_path)
    center = "https://example.org:8771/deploy/hub/"
    ctl.path.parent.mkdir(parents=True, exist_ok=True)
    hub_agent.write_json(ctl.path, {"hub_url": center, "journal_hub": center.rstrip("/")})
    callback = "http://127.0.0.1:8771/old-prefix/worker/results/123"
    with sqlite3.connect(ctl.root / "agent.sqlite3") as conn:
        conn.execute("CREATE TABLE journal(k TEXT PRIMARY KEY, v TEXT)")
        digest = hub_agent.callback_digest(callback, "issued")
        conn.execute("INSERT INTO journal VALUES(?,?)", ("callback:job_123", json.dumps(digest)))

    assert authorized_callback_url(tmp_path, "job_123", callback, "issued") == center + "worker/results/123"
    assert authorized_callback_url(tmp_path, "job_123", callback, "wrong") is None
    hub_agent.write_json(ctl.path, ctl.merged(Settings(hub_url="http://other.example")))
    assert authorized_callback_url(tmp_path, "job_123", callback, "issued") is None


def test_manual_connect_disconnect_and_startup(tmp_path, monkeypatch):
    cfg = dict(hub="http://127.0.0.1:8770",key="x",auto_connect=False,name="test")
    path = tmp_path/"agent.json"
    calls = []
    async def tick(self):
        self.last_heartbeat=time.time()
        calls.append(self.name)
    monkeypatch.setattr(hub_agent.Agent,"tick",tick)
    def run():
        hub_agent.write_json(path,cfg)
        asyncio.run(hub_agent.controlled_run(path,once=True))
    run()
    assert not calls
    cfg.update(command="connect",command_id="1")
    run()
    assert calls==["test"]
    run()  # Restarting with auto-connect off does not replay a consumed Connect.
    assert calls==["test"]
    cfg.update(auto_connect=True,command="disconnect",command_id="2")
    run()
    assert calls==["test"]
    run()
    assert calls==["test","test"]
