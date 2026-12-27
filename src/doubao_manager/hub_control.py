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
from contextlib import closing
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from fastapi import APIRouter, Body, Depends, HTTPException, Request
from pydantic import AliasChoices, BaseModel, Field

from . import hub_agent


def directory(base_dir):
    if os.getenv("DOUBAO_HUB_AGENT_DIR"):
        return Path(os.environ["DOUBAO_HUB_AGENT_DIR"])
    if os.name == "nt" and os.getenv("LOCALAPPDATA") and not os.getenv("DOUBAO_MAC_DATA_HOME"):
        return Path(os.environ["LOCALAPPDATA"]) / "DoubaoHubAgent"
    return Path(base_dir) / "data" / "hub-agent"


def journal_matches(journal, key, value=None):
    with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='journal'").fetchone():
            return False
        row = conn.execute("SELECT v FROM journal WHERE k=?", (key,)).fetchone()
        return row is not None and (value is None or json.loads(row[0]) == value)


def matching_journal(root, key, value=None):
    for journal in root.glob("agent*.sqlite3"):
        if journal_matches(journal, key, value):
            return journal
    return None


def allow_auto_return(base_dir, jid, idem, url="", token=""):
    root = directory(base_dir)
    cfg = hub_agent.read_json(root / "agent.json")
    if cfg.get("auto_return", True):
        return True
    if idem and matching_journal(root,"idem:"+jid,idem):
        return False
    return not url or not matching_journal(root,"callback:"+jid,hub_agent.callback_digest(url,token))


def authorized_callback_url(base_dir, jid, url, token):
    try:
        hub_agent.validate_callback(url)
    except ValueError:
        return None
    root = directory(base_dir)
    result_path = hub_agent.worker_result_path(url)
    parsed = urlsplit(url)
    loopback = parsed.hostname in ("localhost", "127.0.0.1", "::1")
    key = "callback:" + jid
    digest = hub_agent.callback_digest(url, token)
    if result_path:
        config = hub_agent.read_json(root / "agent.json")
        center = hub_agent.config_hub_url(config)
        # A task's upload token belongs to the center that issued it.
        journal = hub_agent.journal_path(config, root)
        if center and journal.is_file() and journal_matches(journal, key, digest):
            return hub_agent.worker_result_url(center, result_path, url)
        # Direct local submissions can have a loopback callback without an Agent journal.
        if not loopback or matching_journal(root, key):
            return None
    if loopback and (token or re.fullmatch(r"/api/v1/doubao-results/[1-9][0-9]*",parsed.path)):
        return hub_agent.secure_service_url(url)
    if matching_journal(root, key, digest):
        return hub_agent.secure_service_url(url)
    return None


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
    extension_origin = bool(origin and urlsplit(origin).scheme == "chrome-extension" and urlsplit(origin).netloc)
    if origin and not extension_origin and (urlsplit(origin).netloc != request.url.netloc or urlsplit(origin).scheme != request.url.scheme):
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
        self.router.add_api_route("/auto-accept",self.set_auto_accept,methods=["PUT"])
        self.router.add_api_route("/connect",self.connect,methods=["POST"])
        self.router.add_api_route("/reapply",self.reapply,methods=["POST"])
        self.router.add_api_route("/disconnect",self.disconnect,methods=["POST"])

    def config(self):
        cfg = hub_agent.read_json(self.path)
        cfg.setdefault("hub_url",cfg.pop("hub", ""))
        cfg.pop("ssh_target", None)
        cfg.pop("key", None)
        cfg.setdefault("name",socket.gethostname())
        cfg.setdefault("auto_connect",True)
        cfg.setdefault("auto_accept",False)
        cfg.setdefault("auto_return",True)
        return cfg

    def status(self):
        cfg = self.config()
        live = hub_agent.read_runtime_json(self.root/"agent-runtime.json")
        state = live.get("state","disconnected")
        command = cfg.get("command")
        if live.get("command") != cfg.get("command_id") and command:
            state = "connecting" if command == "connect" else "disconnecting"
            if time.time() - cfg.get("command_at",0) > 40:
                state = "offline"
        elif state == "connected" and time.time()-live.get("last_heartbeat",0)>45:
            state = "offline"
        elif state in ("reconnecting","removed","pending_approval") and time.time()-live.get("updated",0)>60:
            state = "offline"
        return {**{k:cfg[k] for k in ("hub_url","name","auto_connect","auto_accept","auto_return")},
                "state":state,
                "last_heartbeat":live.get("last_heartbeat") or None,
                "error":live.get("error","") if state in ("reconnecting","removed","pending_approval") else "",
                "center_paused":state=="connected" and live.get("center_paused",False)}

    def merged(self, settings):
        old = self.config()
        try:
            address = hub_agent.hub_url(settings.hub_url)
        except ValueError as exc:
            raise HTTPException(422,str(exc)) from exc
        old_address = old["hub_url"].rstrip("/")
        same_hub = hub_agent.secure_service_url(old_address) == address
        return {**old,**settings.model_dump(),"hub_url":address,
                "auto_accept":settings.auto_accept if "auto_accept" in settings.model_fields_set else old["auto_accept"],
                "journal_hub":old.get("journal_hub",(old["hub_url"] or address).rstrip("/")),
                "journal_scope":old.get("journal_scope",old_address) if same_hub else address,
                "name":settings.name.strip() or socket.gethostname(),"observe_only":False}

    def saved_node_headers(self, cfg):
        journal = hub_agent.journal_path(cfg, self.root)
        if cfg["hub_url"] != hub_agent.secure_service_url(self.config()["hub_url"].rstrip("/")) or not journal.is_file():
            return None
        with closing(sqlite3.connect(journal.resolve().as_uri() + "?mode=ro", uri=True)) as conn:
            records = {k: json.loads(v) for k, v in conn.execute(
                "SELECT k,v FROM journal WHERE k IN ('instance','public_credential')")}
        if not records.get("instance"):
            return None
        headers = {"X-Node-Instance": records["instance"]}
        if hub_agent.public_hub(cfg["hub_url"]):
            if not records.get("public_credential"):
                return None
            headers["X-Node-Credential"] = records["public_credential"]
        return headers

    async def probe(self, cfg):
        try:
            async with httpx.AsyncClient(base_url=cfg["hub_url"],timeout=6,trust_env=False,
                                         verify=hub_agent.service_tls(cfg["hub_url"])) as client:
                r = await client.get("/health")
                if r.status_code != 200 or r.json().get("service")!="doubao-hub":
                    raise HTTPException(422,"该地址没有返回调度中心健康状态")
                r = await client.get("/agent/connection-test")
                if r.status_code in (401,403):
                    raise HTTPException(403,"该来源未启用节点免密钥连接")
                if r.status_code!=200 or r.json().get("ok") is not True:
                    raise HTTPException(502,"节点连接测试接口响应异常")
                headers = self.saved_node_headers(cfg)
                if not headers:
                    return False
                response = await client.get("/agent/work", headers=headers)
                if response.status_code == 409 and response.json().get("detail") == "请先发送节点注册心跳":
                    return False
                if response.status_code in hub_agent.NODE_ACCESS_ERRORS:
                    raise HTTPException(response.status_code, hub_agent.NODE_ACCESS_ERRORS[response.status_code])
                if response.status_code != 200 or not isinstance(response.json(), list):
                    raise HTTPException(502, f"调度中心节点校验接口响应异常（HTTP {response.status_code}）")
                return True
        except httpx.RequestError as exc:
            raise HTTPException(502,"无法连接调度中心，请检查地址和网络") from exc
        except sqlite3.Error as exc:
            raise HTTPException(500,"读取本机节点身份失败，请检查 Agent 的本地记录") from exc
        except (ValueError,AttributeError) as exc:
            raise HTTPException(502,"节点连接测试数据格式异常") from exc

    async def test(self, settings: Settings):
        verified = await self.probe(self.merged(settings))
        return {"ok":True, "node_verified":verified}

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

    def startup(self):
        try:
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

    async def set_auto_accept(self, auto_accept: bool = Body(embed=True)):
        async with self.lock:
            cfg = hub_agent.read_json(self.path)
            cfg["auto_accept"] = auto_accept
            if auto_accept and cfg.get("observe_only"):
                cfg["observe_only"] = False
            hub_agent.write_json(self.path,cfg)
            return {"auto_accept":auto_accept}

    async def connect(self, settings: Settings):
        async with self.lock:
            cfg = self.merged(settings)
            try:
                await self.probe(cfg)
            except HTTPException as exc:
                if exc.status_code != 423:
                    raise
            return self.start_connection(cfg)

    def start_connection(self, cfg):
        cfg.update(command="connect",command_id=secrets.token_hex(12),command_at=time.time())
        hub_agent.write_json(self.path,cfg)
        self.start()
        return self.status()

    async def reapply(self, settings: Settings):
        async with self.lock:
            cfg = self.merged(settings)
            headers = self.saved_node_headers(cfg)
            if not headers:
                raise HTTPException(409, "当前地址没有本机节点记录，请使用首次连接")
            try:
                async with httpx.AsyncClient(base_url=cfg["hub_url"], timeout=6, trust_env=False,
                                             verify=hub_agent.service_tls(cfg["hub_url"])) as client:
                    response = await client.post("/agent/reapply", headers=headers,
                                                 json={"name": cfg["name"]})
                if response.status_code == 404:
                    raise HTTPException(502, "请先更新调度中心以支持重新接入")
                if response.is_error:
                    detail = response.json().get("detail")
                    raise HTTPException(response.status_code, detail if isinstance(detail, str) else "重新接入申请失败")
                state = response.json()["state"]
                if state not in ("pending_approval", "approved"):
                    raise ValueError("unexpected enrollment state")
            except httpx.RequestError as exc:
                raise HTTPException(502, "无法提交申请，请检查调度中心地址和网络") from exc
            except (ValueError, KeyError, TypeError, AttributeError) as exc:
                raise HTTPException(502, "调度中心返回的接入申请状态无效") from exc
            return {**self.start_connection(cfg), "application_state": state}

    async def disconnect(self):
        async with self.lock:
            cfg = self.config()
            if self.status()["state"] not in ("disconnected","offline"):
                cfg.update(command="disconnect",command_id=secrets.token_hex(12),command_at=time.time())
                hub_agent.write_json(self.path,cfg)
            return self.status()
