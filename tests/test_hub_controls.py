import asyncio
import json
import socket
import time

import httpx
import pytest
from fastapi import HTTPException

from doubao_manager import hub_agent
from doubao_manager.hub_control import HubControl, Settings, allow_auto_return


def test_probe_and_settings_preserve_secrets_and_instance(tmp_path, monkeypatch):
    monkeypatch.setenv("DOUBAO_HUB_AGENT_DIR",str(tmp_path))
    ctl = HubControl(tmp_path)
    old = dict(hub="http://localhost:8770",key="node-secret",name="Old",ssh_target="lzg",local_key="local")
    hub_agent.write_json(ctl.path,old)
    verified = []
    async def probe(cfg):
        verified.append(cfg["key"])
    monkeypatch.setattr(ctl,"probe",probe)
    monkeypatch.setattr(ctl,"start",lambda:None)
    opts = Settings(hub=old["hub"],auto_accept=False)
    asyncio.run(ctl.test(opts))
    assert hub_agent.read_json(ctl.path)==old
    data = asyncio.run(ctl.connect(opts))
    assert data["name"]==socket.gethostname() and data["state"]=="connecting"
    assert data["has_key"] and "secret" not in json.dumps(data) and "local_key" not in data
    saved = hub_agent.read_json(ctl.path)
    assert saved["hub_url"]==old["hub"] and "hub" not in saved
    assert "ssh_target" not in saved and saved["local_key"]=="local"
    assert not saved["auto_accept"]
    with pytest.raises(HTTPException):
        ctl.merged(Settings(hub="https://different.example"))
    assert verified==["node-secret","node-secret"]
    for url in ["http://100.64.1.2:9011","http://192.168.2.1:8812","https://example.org:91/path","http://example.org"]:
        candidate=Settings(hub_url=url,key="node-secret")
        assert ctl.merged(candidate)["hub_url"]==url
        assert hub_agent.journal_path(ctl.merged(candidate),tmp_path)==tmp_path/"agent.sqlite3"
    hb = time.time()
    hub_agent.write_json(tmp_path/"agent-runtime.json",dict(state="connected",updated=hb,last_heartbeat=hb,command=saved["command_id"]))
    assert ctl.status()["state"]=="connected"
    asyncio.run(ctl.disconnect())
    assert ctl.status()["state"]=="disconnecting"
    assert ctl.status()["last_heartbeat"]==hb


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
    from doubao_manager.hub_control import allowed_callback, inherit_callback
    callback = "http://myh3.example:9000/result/1"
    inherit_callback(tmp_path, "job_1", "job_3", callback, "issued")
    assert allowed_callback(tmp_path, "job_3", callback, "issued")
    assert not allow_auto_return(tmp_path, "job_3", None, callback, "issued")
    assert allowed_callback(tmp_path,"job_1","http://myh3.example:9000/result/1","issued")
    assert not allowed_callback(tmp_path,"job_1","http://myh3.example:9000/result/1","wrong")
    assert not allowed_callback(tmp_path,"job_1","http://other.example:9000/result/1","issued")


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
