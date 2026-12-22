from __future__ import annotations

import json
import socket
import time
from pathlib import Path
from threading import Event, Thread

import httpx
import pynng
import pytest
from fastapi.testclient import TestClient
from PIL import Image
from sqlalchemy import select
from wcferry import wcf_pb2 as pb

from catgirl.database import RuntimeAction, WeChatEvent
from catgirl.main import create_app
from catgirl.model_client import OpenAICompatibleClient
from catgirl.plugins.types import PluginAction
from test_onebot import configure_model, private_event


class FerryServer:
    """A real NNG peer using the official WeChatFerry wire messages."""

    def __init__(self):
        with socket.socket() as candidate:
            candidate.bind(("127.0.0.1", 0))
            self.port = candidate.getsockname()[1]
        self.commands = pynng.Pair1(listen=f"tcp://127.0.0.1:{self.port}", recv_timeout=100, send_timeout=1000)
        self.messages = pynng.Pair1(listen=f"tcp://127.0.0.1:{self.port + 1}", send_timeout=1000)
        self.stopped = Event()
        self.requests = []
        self.logged_in = True
        self.self_id = "wxid_bot"
        self.send_status = 0
        self.drop_send_reply = False
        self.thread = Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.stopped.is_set():
            try:
                request = pb.Request.FromString(self.commands.recv())
            except pynng.Timeout:
                continue
            except pynng.Closed:
                return
            self.requests.append(request)
            response = pb.Response(func=request.func, status=0)
            if request.func == pb.FUNC_IS_LOGIN:
                response.status = int(self.logged_in)
            elif request.func == pb.FUNC_GET_SELF_WXID:
                response.str = self.self_id
            elif request.func == pb.FUNC_GET_CONTACTS:
                response.contacts.contacts.add(wxid="wxid_admin", code="adminCode")
            elif request.func in {pb.FUNC_SEND_TXT, pb.FUNC_SEND_IMG}:
                if self.drop_send_reply:
                    continue
                response.status = self.send_status
            elif request.func == pb.FUNC_DECRYPT_IMAGE:
                destination = Path(request.dec.dst) / "image.png"
                Image.new("RGB", (32, 32), "blue").save(destination)
                response.str = str(destination)
            try:
                self.commands.send(response.SerializeToString())
            except (pynng.Closed, pynng.Timeout):
                pass

    def emit(self, id=1001, *, group=False, sender="wxid_user", type=1, is_self=False):
        message = pb.WxMsg(id=id, type=type, sender=sender, is_self=is_self,
                           is_group=group, roomid="123@chatroom" if group else "",
                           content="你好", extra="missing-image.dat")
        self.messages.send(pb.Response(func=pb.FUNC_ENABLE_RECV_TXT, wxmsg=message).SerializeToString())

    def close(self):
        self.stopped.set()
        self.commands.close()
        self.messages.close()
        self.thread.join(timeout=2)


@pytest.fixture
def ferry():
    server = FerryServer()
    try:
        yield server
    finally:
        server.close()


def wait_for(predicate, timeout=8):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(0.02)
    raise AssertionError("Timed out waiting for WeChat state")


def connect(client, ferry, **overrides):
    response = client.put("/api/wechat/config", json={
        "enabled": True, "host": "127.0.0.1", "port": ferry.port,
        "api_timeout_seconds": 3, **overrides,
    })
    assert response.status_code == 200, response.text
    wait_for(lambda: client.get("/api/wechat/status").json()["connected"])


def event_status(client, id):
    with client.app.state.database.session_factory() as session:
        event = session.get(WeChatEvent, f"wxid_bot:{id}")
        return event.status if event else None


def test_wechat_fault_notices_are_sent_only_to_super_admins(tmp_path, ferry):
    async def model(request):
        return httpx.Response(503, json={"error": {"message": "failure"}})

    with TestClient(create_app(tmp_path / "data", allow_unconfigured_management=True)) as client:
        configure_model(client)
        url = "/api/wechat/config"
        assert client.put(url, json={"faults_admin_only": True}).status_code == 400
        assert client.put(url, json={"super_admin_ids": ["123@chatroom"]}).status_code == 422
        client.post("/api/providers", json={"name": "备用", "base_url": "https://backup.test/v1", "model": "backup"})
        client.app.state.chat_runtime.model_client = OpenAICompatibleClient(transport=httpx.MockTransport(model))
        connect(client, ferry, group_messages=True, super_admin_ids=["adminCode", "wxid_second", "adminCode"],
                faults_admin_only=True)
        assert client.get(url).json()["super_admin_ids"] == ["adminCode", "wxid_second"]
        ferry.emit(group=True)
        wait_for(lambda: event_status(client, 1001) == "failed")
        client.portal.call(client.app.state.wechat_gateway.send_plugin_action, "baibai_book", PluginAction(
            kind="send_text", payload={"text": "补摘", "conversation_id": "wechat:wxid_bot:group:123@chatroom",
                                       "backlog_notice": True},
        ))
        sent = [r.txt.receiver for r in ferry.requests if r.func == pb.FUNC_SEND_TXT]
        assert sent == ["wxid_admin", "wxid_second"] * 3


def test_config_defaults_validation_and_persistence(tmp_path):
    data = tmp_path / "data"
    with TestClient(create_app(data, allow_unconfigured_management=True)) as client:
        assert client.get("/api/wechat/config").json()["enabled"] is False
        assert client.get("/api/wechat/config").json()["port"] == 10086
        for bad in [{"port": 65535}, {"host": "ws://localhost"}, {"host": "localhost:10086"}, {"private_allowlist": ["../bad"]}]:
            assert client.put("/api/wechat/config", json=bad).status_code == 422
        saved = client.put("/api/wechat/config", json={"port": 12000, "private_allowlist": ["wxid_user", "wxid_user"]})
        assert saved.json()["private_allowlist"] == ["wxid_user"]
        assert client.get("/api/onebot/config").json()["enabled"] is False
    with TestClient(create_app(data, allow_unconfigured_management=True)) as client:
        assert client.get("/api/wechat/config").json()["port"] == 12000


@pytest.mark.parametrize("group", [False, True])
def test_model_reply_deduplication_allowlists_and_qq_coexistence(tmp_path, ferry, group):
    calls = []
    async def model(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "微信回复"}, "finish_reason": "stop"}]})

    with TestClient(create_app(tmp_path / "data", allow_unconfigured_management=True)) as client:
        configure_model(client)
        client.app.state.chat_runtime.model_client = OpenAICompatibleClient(transport=httpx.MockTransport(model))
        connect(client, ferry, group_messages=group, private_allowlist=["wxid_user"], group_allowlist=["123@chatroom"])
        client.put("/api/onebot/config", json={"enabled": True})
        with client.websocket_connect("/onebot/v11/ws", headers={"X-Self-ID": "90001"}) as qq:
            ferry.emit(group=group)
            wait_for(lambda: event_status(client, 1001) == "completed")
            client.portal.call(client.app.state.action_executor.queue.join)
            sent = [r for r in ferry.requests if r.func == pb.FUNC_SEND_TXT]
            assert len(sent) == 1
            assert sent[0].txt.receiver == ("123@chatroom" if group else "wxid_user")
            assert sent[0].txt.msg == "微信回复"
            ferry.emit(group=group)
            ferry.emit(1002, group=group, is_self=True)
            ferry.emit(1003, type=49)
            ferry.emit(1004, sender="blocked")
            qq.send_json(private_event())
            reply = qq.receive_json()
            assert reply["action"] == "send_private_msg"
            qq.send_json({"echo": reply["echo"], "status": "ok", "retcode": 0, "data": {"message_id": 2002}})
            client.portal.call(client.app.state.action_executor.queue.join)
        ferry.emit(1005, group=group)
        wait_for(lambda: event_status(client, 1005) == "completed")
        client.portal.call(client.app.state.action_executor.queue.join)
        assert len([r for r in ferry.requests if r.func == pb.FUNC_SEND_TXT]) == 2
        assert len(calls) == 3
        with client.app.state.database.session_factory() as session:
            assert len(session.scalars(select(WeChatEvent)).all()) == 2


def test_images_reach_model_and_outbound_paths_are_checked(tmp_path, ferry):
    calls = []
    async def model(request):
        calls.append(json.loads(request.content))
        return httpx.Response(200, json={"choices": [{"message": {"content": "看见图片"}, "finish_reason": "stop"}]})
    with TestClient(create_app(tmp_path / "data", allow_unconfigured_management=True)) as client:
        configure_model(client)
        client.app.state.chat_runtime.model_client = OpenAICompatibleClient(transport=httpx.MockTransport(model))
        connect(client, ferry)
        ferry.emit(type=3)
        wait_for(lambda: event_status(client, 1001) == "completed")
        content = calls[0]["messages"][-1]["content"]
        assert any(part["type"] == "image_url" and part["image_url"]["url"].startswith("data:image/") for part in content)
        image = tmp_path / "data" / "out.png"
        Image.new("RGB", (32, 32)).save(image)
        action = PluginAction(kind="send_image", payload={"conversation_id": "wechat:wxid_bot:private:wxid_user", "asset_ref": str(image)})
        client.portal.call(client.app.state.wechat_gateway.send_plugin_action, "test", action)
        sent = [r for r in ferry.requests if r.func == pb.FUNC_SEND_IMG]
        assert len(sent) == 1 and sent[0].file.receiver == "wxid_user"
        outside = tmp_path / "outside.png"
        Image.new("RGB", (32, 32)).save(outside)
        action.payload["asset_ref"] = str(outside)
        with pytest.raises(Exception, match="允许"):
            client.portal.call(client.app.state.wechat_gateway.send_plugin_action, "test", action)


def test_logout_reconnect_and_pending_delivery(tmp_path, ferry):
    with TestClient(create_app(tmp_path / "data", allow_unconfigured_management=True)) as client:
        connect(client, ferry)
        ferry.logged_in = False
        wait_for(lambda: not client.get("/api/wechat/status").json()["connected"])
        action = PluginAction(kind="send_text", payload={"conversation_id": "wechat:wxid_bot:private:wxid_user", "text": "恢复后发送"})
        action_id = client.portal.call(client.app.state.action_executor.submit, "test", action)
        client.portal.call(client.app.state.action_executor.queue.join)
        with client.app.state.database.session_factory() as session:
            assert session.get(RuntimeAction, action_id).status == "pending"
        ferry.logged_in = True
        wait_for(lambda: client.get("/api/wechat/status").json()["connected"])
        client.portal.call(client.app.state.action_executor.queue.join)
        assert len([r for r in ferry.requests if r.func == pb.FUNC_SEND_TXT]) == 1
        client.put("/api/wechat/config", json={"enabled": False})
        assert client.get("/api/wechat/status").json()["connected"] is False


def test_uncertain_send_is_not_repeated_after_reconnection(tmp_path, ferry):
    with TestClient(create_app(tmp_path / "data", allow_unconfigured_management=True)) as client:
        connect(client, ferry)
        ferry.drop_send_reply = True
        action = PluginAction(kind="send_text", payload={"conversation_id": "wechat:wxid_bot:private:wxid_user", "text": "只发送一次"})
        action_id = client.portal.call(client.app.state.action_executor.submit, "test", action)
        client.portal.call(client.app.state.action_executor.queue.join)
        with client.app.state.database.session_factory() as session:
            assert session.get(RuntimeAction, action_id).status == "failed"
        wait_for(lambda: client.get("/api/wechat/status").json()["connected"])
        client.portal.call(client.app.state.action_executor.queue.join)
        assert len([r for r in ferry.requests if r.func == pb.FUNC_SEND_TXT]) == 1


def test_changed_login_does_not_send_from_the_wrong_account(tmp_path, ferry):
    with TestClient(create_app(tmp_path / "data", allow_unconfigured_management=True)) as client:
        connect(client, ferry)
        ferry.self_id = "wxid_other"
        action = PluginAction(kind="send_text", payload={"conversation_id": "wechat:wxid_bot:private:wxid_user", "text": "原账号回复"})
        action_id = client.portal.call(client.app.state.action_executor.submit, "test", action)
        client.portal.call(client.app.state.action_executor.queue.join)
        with client.app.state.database.session_factory() as session:
            assert session.get(RuntimeAction, action_id).status == "pending"
        assert not [r for r in ferry.requests if r.func == pb.FUNC_SEND_TXT]


def test_nonzero_send_status_is_reported_as_failure(tmp_path, ferry):
    with TestClient(create_app(tmp_path / "data", allow_unconfigured_management=True)) as client:
        connect(client, ferry)
        ferry.send_status = 17
        action = PluginAction(kind="send_text", payload={"conversation_id": "wechat:wxid_bot:private:wxid_user", "text": "消息"})
        action_id = client.portal.call(client.app.state.action_executor.submit, "test", action)
        client.portal.call(client.app.state.action_executor.queue.join)
        with client.app.state.database.session_factory() as session:
            record = session.get(RuntimeAction, action_id)
            assert record.status == "failed" and "17" in record.error
        assert client.get("/api/wechat/status").json()["failed_actions"] == 1
        assert client.get("/api/onebot/status").json()["failed_actions"] == 0
