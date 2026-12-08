"""Local manager controls for the independent outbound Hub Agent."""
import asyncio
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import AliasChoices, BaseModel, Field

from . import hub_agent


def directory(base_dir):
    if os.getenv("DOUBAO_HUB_AGENT_DIR"):
        return Path(os.environ["DOUBAO_HUB_AGENT_DIR"])
    if os.name == "nt" and os.getenv("LOCALAPPDATA") and not os.getenv("DOUBAO_MAC_DATA_HOME"):
        return Path(os.environ["LOCALAPPDATA"]) / "DoubaoHubAgent"
    return Path(base_dir) / "data" / "hub-agent"


def matching_journal(root, key, value):
    for journal in root.glob("agent*.sqlite3"):
        conn = sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='journal'").fetchone():
                continue
            row = conn.execute("SELECT v FROM journal WHERE k=?", (key,)).fetchone()
            if row and json.loads(row[0]) == value:
                return journal
        finally:
            conn.close()
    return None


def allow_auto_return(base_dir, jid, idem, url="", token=""):
    root = directory(base_dir)
    cfg = hub_agent.read_json(root / "agent.json")
    if cfg.get("auto_return", True):
        return True
    if idem and matching_journal(root,"idem:"+jid,idem):
        return False
    return not url or not matching_journal(root,"callback:"+jid,hub_agent.callback_digest(url,token))


def allowed_callback(base_dir, jid, url, token):
    try:
        hub_agent.validate_callback(url)
    except ValueError:
        return False
    parsed = urlsplit(url)
    if parsed.hostname in ("localhost","127.0.0.1","::1") and (token or re.fullmatch(r"/api/v1/doubao-results/[1-9][0-9]*",parsed.path)):
        return True
    return bool(matching_journal(directory(base_dir), "callback:"+jid, hub_agent.callback_digest(url,token)))


def inherit_callback(base_dir, parent, child, url, token):
    if url:
        digest = hub_agent.callback_digest(url,token)
        journal = matching_journal(directory(base_dir),"callback:"+parent,digest)
        if journal:
            conn = sqlite3.connect(journal)
            try:
                with conn:
                    conn.execute("INSERT OR REPLACE INTO journal VALUES(?,?)",("callback:"+child,json.dumps(digest)))
            finally:
                conn.close()


class Settings(BaseModel):
    hub_url: str = Field(min_length=1,max_length=2048,validation_alias=AliasChoices("hub_url","hub"))
    name: str = Field(default="",max_length=100)
    auto_connect: bool = True
    auto_accept: bool = True
    auto_return: bool = True


def local_ui(request: Request):
    allowed = ("127.0.0.1","::1","localhost")
    if request.url.hostname not in allowed or not request.client or request.client.host not in allowed:
        raise HTTPException(403, "请从本机管理工具操作")
    origin = request.headers.get("origin")
    if origin and (urlsplit(origin).netloc != request.url.netloc or urlsplit(origin).scheme != request.url.scheme):
        raise HTTPException(403, "请求来源无效")


class HubControl:
    def __init__(self, base_dir):
        self.root = directory(base_dir)
        self.path = self.root / "agent.json"
        self.child = None
        self.lock = asyncio.Lock()
        self.router = APIRouter(prefix="/api/hub",dependencies=[Depends(local_ui)])
        self.router.add_api_route("/status",self.status,methods=["GET"])
        self.router.add_api_route("/test",self.test,methods=["POST"])
        self.router.add_api_route("/settings",self.save,methods=["PUT"])
        self.router.add_api_route("/connect",self.connect,methods=["POST"])
        self.router.add_api_route("/disconnect",self.disconnect,methods=["POST"])

    def config(self):
        cfg = hub_agent.read_json(self.path)
        cfg.setdefault("hub_url",cfg.pop("hub", ""))
        cfg.pop("ssh_target", None)
        cfg.pop("key", None)
        cfg.setdefault("name",socket.gethostname())
        cfg.setdefault("auto_connect",True)
        cfg.setdefault("auto_accept",not cfg.get("observe_only",False))
        cfg.setdefault("auto_return",True)
        return cfg

    def status(self):
        cfg = self.config()
        live = hub_agent.read_json(self.root/"agent-runtime.json")
        state = live.get("state","disconnected")
        command = cfg.get("command")
        if live.get("command") != cfg.get("command_id") and command:
            state = "connecting" if command == "connect" else "disconnecting"
            if time.time() - cfg.get("command_at",0) > 40:
                state = "offline"
        elif state == "connected" and time.time()-live.get("last_heartbeat",0)>45:
            state = "offline"
        elif state == "reconnecting" and time.time()-live.get("updated",0)>60:
            state = "offline"
        return {**{k:cfg[k] for k in ("hub_url","name","auto_connect","auto_accept","auto_return")},
                "state":state,
                "last_heartbeat":live.get("last_heartbeat") or None,
                "error":live.get("error","") if state=="reconnecting" else "",
                "center_paused":state=="connected" and live.get("center_paused",False)}

    def merged(self, settings):
        old = self.config()
        try:
            address = hub_agent.hub_url(settings.hub_url)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        return {**old,**settings.model_dump(),"hub_url":address,
                "journal_hub":old.get("journal_hub",(old["hub_url"] or address).rstrip("/")),
                "journal_scope":old.get("journal_scope",address) if old["hub_url"].rstrip("/")==address else address,
                "name":settings.name.strip() or socket.gethostname(),"observe_only":False}

    async def probe(self, cfg):
        try:
            async with httpx.AsyncClient(base_url=cfg["hub_url"],timeout=6,trust_env=False) as client:
                r = await client.get("/health")
                if r.status_code != 200 or r.json().get("service")!="doubao-hub":
                    raise HTTPException(422,"该地址没有返回调度中心健康状态")
                r = await client.get("/agent/connection-test")
                if r.status_code in (401,403):
                    raise HTTPException(403,"该来源未启用节点免密钥连接")
                if r.status_code!=200 or r.json().get("ok") is not True:
                    raise HTTPException(502,"节点连接测试接口响应异常")
        except (httpx.HTTPError,ValueError,AttributeError) as exc:
            raise HTTPException(502,"无法连接调度中心，请检查地址和网络") from exc

    async def test(self, settings: Settings):
        await self.probe(self.merged(settings))
        return {"ok":True}

    def start(self):
        if self.child and self.child.poll() is None:
            return
        try:
            with hub_agent.single_instance(self.root/"agent.lock"):
                pass
        except (PermissionError,BlockingIOError):
            return
        if os.name == "nt" and (self.root / "start.ps1").is_file():
            # Reuse the installed standalone worker and its persistent node identity.
            result = subprocess.run(["schtasks.exe","/Run","/TN","Doubao Hub Agent"],
                                    creationflags=subprocess.CREATE_NO_WINDOW,capture_output=True)
            if result.returncode == 0:
                return
        if getattr(sys,"frozen",False):
            args = [sys.executable,"--hub-agent"]
        else:
            args = [sys.executable,str(Path(hub_agent.__file__).resolve())]
        self.child = subprocess.Popen([*args,"--config",str(self.path)],
            creationflags=getattr(subprocess,"CREATE_NO_WINDOW",0),
            stdin=subprocess.DEVNULL,stdout=subprocess.DEVNULL,stderr=subprocess.DEVNULL)

    def startup(self, defaults: Settings | None = None):
        try:
            if defaults is not None:
                saved = hub_agent.read_json(self.path)
                cfg = self.merged(defaults)
                if cfg != saved:
                    hub_agent.write_json(self.path, cfg)
            else:
                cfg = self.config()
            if cfg.get("auto_connect") and cfg.get("hub_url"):
                self.start()
        except (OSError, ValueError):
            logging.getLogger(__name__).exception("Hub Agent startup failed")

    async def shutdown(self):
        if self.child and self.child.poll() is None:
            self.child.terminate()
            await asyncio.to_thread(self.child.wait)

    async def save(self, settings: Settings):
        async with self.lock:
            cfg = self.merged(settings)
            hub_agent.write_json(self.path,cfg)
            return self.status()

    async def connect(self, settings: Settings):
        async with self.lock:
            cfg = self.merged(settings)
            await self.probe(cfg)
            cfg.update(command="connect",command_id=secrets.token_hex(12),command_at=time.time())
            hub_agent.write_json(self.path,cfg)
            self.start()
            return self.status()

    async def disconnect(self):
        async with self.lock:
            cfg = self.config()
            if self.status()["state"] not in ("disconnected","offline"):
                cfg.update(command="disconnect",command_id=secrets.token_hex(12),command_at=time.time())
                hub_agent.write_json(self.path,cfg)
            return self.status()
