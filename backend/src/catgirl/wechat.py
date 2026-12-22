from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

import pynng
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from wcferry import wcf_pb2 as pb

from .action_executor import ActionExecutor, OutboundUnavailable
from .chat_runtime import ChatRuntime
from .database import Database, RuntimeAction, WeChatConfig, WeChatEvent
from .media import MAX_SOURCE_BYTES, normalize_image_bytes
from .onebot import OneBotGateway
from .plugins.types import PluginAction


LOGGER = logging.getLogger("catgirl.wechat")
WECHAT_ROUTE = re.compile(r"^wechat:([A-Za-z0-9_@.-]+):(private|group):([A-Za-z0-9_@.-]+)$")


class WeChatGateway:
    def __init__(self, database: Database, chat_runtime: ChatRuntime,
                 action_executor: ActionExecutor, onebot: OneBotGateway, data_dir: Path):
        self.database = database
        self.chat_runtime = chat_runtime
        self.action_executor = action_executor
        self.onebot = onebot
        self.data_dir = data_dir.resolve()
        self.command: pynng.Pair1 | None = None
        self.messages: pynng.Pair1 | None = None
        self.command_lock = asyncio.Lock()
        self.task: asyncio.Task | None = None
        self.event_tasks: set[asyncio.Task] = set()
        self.connected = False
        self.self_id = ""
        self.connected_at: datetime | None = None
        self.last_event_at: datetime | None = None
        self.connection_error = ""

    def config(self) -> WeChatConfig:
        with self.database.session_factory() as session:
            config = session.get(WeChatConfig, 1)
            if config is None:
                config = WeChatConfig(id=1)
                session.add(config)
                session.commit()
                session.refresh(config)
            session.expunge(config)
            return config

    async def startup(self) -> None:
        if self.config().enabled:
            self.task = asyncio.create_task(self._run(), name="wechat-rpc")

    async def shutdown(self) -> None:
        if self.task is not None:
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
            self.task = None
        tasks = list(self.event_tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.event_tasks.clear()
        self._close()

    async def apply_config_change(self) -> None:
        await self.shutdown()
        self.connection_error = ""
        await self.startup()

    def _close(self) -> None:
        self.connected = False
        self.self_id = ""
        self.connected_at = None
        for socket in (self.command, self.messages):
            if socket is not None:
                socket.close()
        self.command = self.messages = None

    async def _rpc(self, request: pb.Request, field: str = "status") -> pb.Response:
        async with self.command_lock:
            socket = self.command
            if socket is None:
                raise OutboundUnavailable("WeChatFerry 未连接")
            try:
                await socket.asend(request.SerializeToString())
                response = pb.Response()
                response.ParseFromString(await socket.arecv())
                if response.func != request.func or response.WhichOneof("msg") != field:
                    raise RuntimeError("WeChatFerry 响应与请求不匹配，请检查服务版本")
                return response
            except BaseException:
                # A timed-out request must not consume a later request's response.
                if self.command is socket:
                    self._close()
                raise

    async def _run(self) -> None:
        while True:
            config = self.config()
            try:
                host = f"[{config.host}]" if ":" in config.host else config.host
                self.command = pynng.Pair1(
                    dial=f"tcp://{host}:{config.port}", block_on_dial=False,
                    send_timeout=config.api_timeout_seconds * 1000,
                    recv_timeout=config.api_timeout_seconds * 1000, async_backend="asyncio",
                )
                if (await self._rpc(pb.Request(func=pb.FUNC_IS_LOGIN))).status != 1:
                    raise RuntimeError("WeChatFerry 已连接，请先在微信客户端登录")
                self.self_id = (await self._rpc(pb.Request(func=pb.FUNC_GET_SELF_WXID), "str")).str
                if not re.fullmatch(r"[A-Za-z0-9_@.-]{1,128}", self.self_id):
                    raise RuntimeError("WeChatFerry 未返回有效的登录账号")
                if (await self._rpc(pb.Request(func=pb.FUNC_ENABLE_RECV_TXT, flag=False))).status != 0:
                    raise RuntimeError("WeChatFerry 启用消息接收失败")
                self.messages = pynng.Pair1(
                    dial=f"tcp://{host}:{config.port + 1}", block_on_dial=False,
                    recv_timeout=1000, recv_max_size=32 * 1024 * 1024, async_backend="asyncio",
                )
                deadline = asyncio.get_running_loop().time() + config.api_timeout_seconds
                while not self.messages.pipes:
                    if asyncio.get_running_loop().time() >= deadline:
                        raise RuntimeError(f"WeChatFerry 消息端口 {config.port + 1} 未连接")
                    await asyncio.sleep(0.05)
                self.connected = True
                self.connection_error = ""
                self.connected_at = datetime.now(timezone.utc)
                await self.action_executor.retry_pending_outbound()
                next_check = asyncio.get_running_loop().time() + 5
                while self.connected and self.messages is not None:
                    if asyncio.get_running_loop().time() >= next_check:
                        if (await self._rpc(pb.Request(func=pb.FUNC_IS_LOGIN))).status != 1:
                            raise RuntimeError("微信已退出登录")
                        account = (await self._rpc(pb.Request(func=pb.FUNC_GET_SELF_WXID), "str")).str
                        if account != self.self_id:
                            raise RuntimeError("微信登录账号已变更，正在重新连接")
                        if self.messages is None or not self.messages.pipes:
                            raise RuntimeError("WeChatFerry 消息连接已断开")
                        next_check = asyncio.get_running_loop().time() + 5
                    try:
                        data = await self.messages.arecv()
                    except pynng.Timeout:
                        continue
                    response = pb.Response()
                    response.ParseFromString(data)
                    if response.WhichOneof("msg") != "wxmsg":
                        continue
                    self.last_event_at = datetime.now(timezone.utc)
                    task = asyncio.create_task(self._handle_message(response.wxmsg, self.self_id))
                    self.event_tasks.add(task)
                    task.add_done_callback(self.event_tasks.discard)
                raise RuntimeError("WeChatFerry 连接已断开")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.connection_error = f"{type(exc).__name__}: {exc}"
                LOGGER.warning("微信连接失败 | %s", self.connection_error)
            finally:
                self._close()
            await asyncio.sleep(3)

    def _finish_event(self, key: str, status: str, error: str = "") -> None:
        with self.database.session_factory() as session:
            event = session.get(WeChatEvent, key)
            if event is not None:
                event.status, event.error = status, error[:4000]
                session.commit()

    async def _handle_message(self, message: pb.WxMsg, self_id: str) -> None:
        config = self.config()
        if not config.enabled or message.is_self or message.sender == self_id or message.type not in {1, 3}:
            return
        kind = "group" if message.is_group else "private"
        target = message.roomid if message.is_group else message.sender
        enabled = config.group_messages if message.is_group else config.private_messages
        allowlist = config.group_allowlist if message.is_group else config.private_allowlist
        route = f"wechat:{self_id}:{kind}:{target}"
        if not enabled or (allowlist and target not in allowlist) or not WECHAT_ROUTE.fullmatch(route):
            return
        if not message.id or not message.sender:
            return
        key = f"{self_id}:{message.id}"
        with self.database.session_factory() as session:
            if session.get(WeChatEvent, key) is not None:
                return
            session.add(WeChatEvent(event_key=key))
            try:
                session.commit()
            except IntegrityError:
                return
        async def notify_failure(failed_name, next_name, error):
            current = self.config()
            if current.faults_admin_only:
                text = (f"API配置·{failed_name} 调用失败，故障转移至 API配置·{next_name}" if next_name else
                        f"API配置·{failed_name} 调用失败，所有 API 配置均不可用。\n完整报错：\n{self.onebot._format_model_error(error)}")
                await self._send_admin_notice(self_id, current.super_admin_ids, text)

        try:
            images, media_refs = [], []
            if message.type == 3:
                image, ref = await self._receive_image(message)
                images.append(image)
                media_refs.append({"kind": "image", "ref": ref, "name": Path(ref).name})
            await self.chat_runtime.handle_user_message(
                conversation_id=route, user_id=message.sender,
                text=message.content if message.type == 1 else "（图片）",
                channel=f"wechat_{kind}", model_images=images, media_refs=media_refs,
                provider_failure_notifier=notify_failure,
            )
            self._finish_event(key, "completed")
        except asyncio.CancelledError:
            self._finish_event(key, "cancelled")
            raise
        except Exception as exc:
            self._finish_event(key, "failed", f"{type(exc).__name__}: {exc}")
            LOGGER.error("微信消息处理失败 | %s: %s", type(exc).__name__, exc)

    async def _receive_image(self, message: pb.WxMsg):
        if not message.extra:
            raise RuntimeError("微信图片消息缺少附件路径")
        directory = self.data_dir / "media" / "received" / "wechat" / uuid4().hex
        directory.mkdir(parents=True, exist_ok=True)
        await asyncio.sleep(1)  # WeChat needs time to persist the attachment record.
        if not Path(message.extra).is_file():
            request = pb.Request(func=pb.FUNC_DOWNLOAD_ATTACH)
            request.att.id, request.att.extra = message.id, message.extra
            if (await self._rpc(request)).status != 0:
                raise RuntimeError("微信图片下载失败")
        deadline = asyncio.get_running_loop().time() + self.config().api_timeout_seconds
        while asyncio.get_running_loop().time() < deadline:
            request = pb.Request(func=pb.FUNC_DECRYPT_IMAGE)
            request.dec.src, request.dec.dst = message.extra, str(directory)
            result = (await self._rpc(request, "str")).str
            if result:
                path = Path(result).resolve()
                if directory not in path.parents or not path.is_file():
                    raise RuntimeError("微信图片不可读取，图片收发需要与 WeChatFerry 使用相同的文件路径")
                with path.open("rb") as source:
                    data = source.read(MAX_SOURCE_BYTES + 1)
                image = await asyncio.to_thread(normalize_image_bytes, data)
                extension = {"image/jpeg": ".jpg", "image/png": ".png", "image/webp": ".webp", "image/gif": ".gif"}[image.mime_type]
                saved = directory / f"normalized{extension}"
                saved.write_bytes(image.data)
                return image, saved.relative_to(self.data_dir).as_posix()
            await asyncio.sleep(1)
        raise RuntimeError("微信图片解密超时")

    async def _send_admin_notice(self, account: str, admins: list[str], text: str) -> None:
        contacts = {}
        if any(not admin.startswith("wxid_") for admin in admins):
            response = await self._rpc(pb.Request(func=pb.FUNC_GET_CONTACTS), "contacts")
            for contact in response.contacts.contacts:
                if contact.wxid and "@" not in contact.wxid:
                    contacts[contact.wxid] = contact.wxid
                    if contact.code:
                        contacts[contact.code] = contact.wxid
        receivers = dict.fromkeys(admin if admin.startswith("wxid_") else contacts.get(admin) for admin in admins)
        for receiver in receivers:
            if not receiver:
                LOGGER.warning("无法在微信联系人中找到超级管理员，请核对微信号或填写 wxid")
                continue
            request = pb.Request(func=pb.FUNC_SEND_TXT)
            request.txt.msg, request.txt.receiver = text, receiver
            try:
                await self._send_request(account, request)
            except (RuntimeError, OutboundUnavailable) as exc:
                LOGGER.warning("微信超级管理员故障通知发送失败 | %s", exc)

    async def send_plugin_action(self, plugin_id: str, action: PluginAction) -> dict:
        route = str(action.payload.get("conversation_id", ""))
        match = WECHAT_ROUTE.fullmatch(route)
        if match is None:
            raise ValueError("微信会话地址无效")
        if not self.connected or match[1] != self.self_id:
            raise OutboundUnavailable("该微信账号未连接")
        if action.kind == "send_text":
            text = await self.onebot._filter_qq_text(
                str(action.payload.get("text", "")), conversation_id=route,
                source_plugin_id=plugin_id, character_id=str(action.payload.get("character_id", "")),
                channel="wechat",
            )
            if not text:
                return {"skipped": True}
            if plugin_id == "baibai_book" and action.payload.get("backlog_notice") is True:
                config = self.config()
                if config.faults_admin_only:
                    await self._send_admin_notice(match[1], config.super_admin_ids, text)
                    return {"status": 0}
            request = pb.Request(func=pb.FUNC_SEND_TXT)
            request.txt.msg, request.txt.receiver = text, match[3]
        elif action.kind == "send_image":
            path = self.onebot._safe_image_path(str(action.payload.get("asset_ref", "")))
            request = pb.Request(func=pb.FUNC_SEND_IMG)
            request.file.path, request.file.receiver = str(path), match[3]
        else:
            raise ValueError(f"不支持的微信动作：{action.kind}")
        return await self._send_request(match[1], request)

    async def _send_request(self, self_id: str, request: pb.Request) -> dict:
        if not self.connected or self_id != self.self_id:
            raise OutboundUnavailable("该微信账号未连接")
        account = (await self._rpc(pb.Request(func=pb.FUNC_GET_SELF_WXID), "str")).str
        if account != self_id:
            self._close()
            raise OutboundUnavailable("微信登录账号已变更")
        # Do not retry uncertain sends: a lost acknowledgement may still mean delivery.
        response = await self._rpc(request)
        if response.status != 0:
            raise RuntimeError(f"WeChatFerry 发送失败：{response.status}")
        return {"status": 0}

    def status(self) -> dict:
        with self.database.session_factory() as session:
            counts = dict(session.execute(
                select(RuntimeAction.status, func.count()).where(
                    RuntimeAction.conversation_id.startswith("wechat:"),
                    RuntimeAction.kind.in_(ActionExecutor.OUTBOUND_ACTIONS),
                ).group_by(RuntimeAction.status)
            ).all())
        return {
            "enabled": self.config().enabled, "connected": self.connected,
            "self_id": self.self_id if self.connected else "", "connected_at": self.connected_at,
            "last_event_at": self.last_event_at, "connection_error": self.connection_error,
            "pending_actions": counts.get("pending", 0), "failed_actions": counts.get("failed", 0),
        }
