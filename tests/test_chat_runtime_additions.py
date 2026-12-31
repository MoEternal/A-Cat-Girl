import asyncio
import sys
from io import BytesIO
from unittest.mock import AsyncMock

import pytest
from PIL import Image
from test_model_runtime import configure_runtime, make_client

from catgirl.chat_runtime import ChatRuntime
from catgirl.media import normalize_image_bytes
from catgirl.model_client import ChatCompletionResult
from catgirl.plugins import PluginEvent
from catgirl.prompt_compiler import CompiledMessage


def _contents(messages: list[CompiledMessage]) -> list[str]:
    return [message.content for message in messages]


def _native(key: str, content: str, depth: int, role: str = "system") -> dict:
    return {
        "source": "baibai_book",
        "key": key,
        "position": 1,
        "depth": depth,
        "role": role,
        "content": content,
    }


def test_baibai_additions_follow_sillytavern_in_chat_depths() -> None:
    compiled = [
        CompiledMessage("system", "主系统提示", "main"),
        CompiledMessage("user", "第一条", "chatHistory"),
        CompiledMessage("assistant", "第二条", "chatHistory"),
        CompiledMessage("user", "第三条", "chatHistory"),
        CompiledMessage("system", "历史后提示", "postHistory"),
    ]
    additions = [
        _native("history", "D9999", 9999),
        _native("latest", "D0", 0),
        _native("before-latest", "D1", 1),
        _native("before-second-latest", "D2", 2),
    ]

    result = ChatRuntime._insert_additions(compiled, additions)

    assert _contents(result) == [
        "主系统提示",
        "D9999",
        "第一条",
        "D2",
        "第二条",
        "D1",
        "第三条",
        "D0",
        "历史后提示",
    ]


def test_baibai_additions_use_native_key_and_role_order() -> None:
    compiled = [
        CompiledMessage("user", "第一条", "chatHistory"),
        CompiledMessage("assistant", "第二条", "chatHistory"),
    ]
    additions = [
        _native("z-system", "系统乙", 1),
        _native("assistant", "助手", 1, "assistant"),
        _native("a-system", "系统甲", 1),
        _native("user", "用户", 1, "user"),
    ]

    result = ChatRuntime._insert_additions(compiled, additions)

    assert [(message.role, message.content) for message in result] == [
        ("user", "第一条"),
        ("system", "系统甲\n系统乙"),
        ("user", "用户"),
        ("assistant", "助手"),
        ("assistant", "第二条"),
    ]


def test_additions_without_native_depth_keep_existing_position() -> None:
    compiled = [
        CompiledMessage("system", "主系统提示", "main"),
        CompiledMessage("user", "旧问题", "chatHistory"),
        CompiledMessage("assistant", "旧回答", "chatHistory"),
        CompiledMessage("user", "最新问题", "chatHistory"),
    ]

    result = ChatRuntime._insert_additions(
        compiled,
        [{"role": "system", "content": "普通插件提示"}],
    )

    assert _contents(result) == [
        "主系统提示",
        "旧问题",
        "旧回答",
        "普通插件提示",
        "最新问题",
    ]


@pytest.fixture
def surf(tmp_path, monkeypatch):
    with make_client(tmp_path) as client:
        configure_runtime(client)
        manager = client.app.state.plugin_manager
        client.portal.call(manager.configure, "video_browse", True, {"auto_browse": True, "platform": "B 站"})
        plugin = manager.records["video_browse"].instance
        module = sys.modules[plugin.__class__.__module__]
        buffer = BytesIO()
        Image.new("RGB", (96, 54), "green").save(buffer, format="JPEG")
        image = normalize_image_bytes(buffer.getvalue())

        def browse(platform, query, urls):
            if urls:
                return [({"title": "海边", "url": url, "comments": ["真好看{{user}}"]}, image) for url in urls]
            assert platform == "bilibili"
            return [{"url": "https://www.bilibili.com/video/BV1234567890/", "title": "海边"}]

        monkeypatch.setattr(module, "_browse", browse)
        model = AsyncMock()
        client.app.state.chat_runtime.model_client.complete = model
        yield client, plugin, model


def test_agent_keeps_tool_data_out_of_history(surf):
    client, plugin, model = surf
    model.side_effect = [ChatCompletionResult(text=text, total_tokens=12) for text in (
        '<tool>{"browse":"bilibili","query":"海边"}</tool>', '<tool>{"watch":[1]}</tool>', "海边很好看。",
    )]
    route = "qq:100:private:1"
    reply = client.portal.call(client.app.state.chat_runtime.handle_user_message, route, "1", "去B站看看海边")
    assert reply.text == "海边很好看。" and reply.total_tokens == 36
    assert model.await_count == 3
    request = model.await_args.args[1]
    assert "候选编号" in request.messages[-3]["content"]
    parts = request.messages[-1]["content"]
    assert parts[0]["type"] == "image_url" and "真好看{{user}}" in parts[1]["text"]
    history = client.get(f"/api/runtime/conversations/{route}/messages").json()
    assert [m["content"] for m in history] == ["去B站看看海边", reply.text]
    assert "base64" not in str(history) and "base64" not in client.get("/api/runtime/actions").text


@pytest.mark.parametrize("decision, share", [('<share id="1">想和你一起看海</share>', True), ('<skip/>', False),
                                             ('<share id="9">没有看过</share>', False)])
def test_scheduled_agent_only_shares_watched_video(surf, decision, share):
    client, plugin, model = surf
    route = "qq:100:private:1"
    plugin.on_user_message(plugin.context, PluginEvent(name="on_user_message", conversation_id=route))
    plugin.due = 0
    action = plugin.check_idle(plugin.context).actions[0]
    model.side_effect = [ChatCompletionResult(text='<tool>{"watch":[1]}</tool>'), ChatCompletionResult(text=decision)]
    reply = client.portal.call(client.app.state.chat_runtime.generate_from_action, "video_browse", action.payload)
    assert model.await_count == 2
    assert reply.consumed is not share
    assert bool(reply.outbound_actions) is share
    history = client.get(f"/api/runtime/conversations/{route}/messages").json()
    if share:
        assert reply.text == "想和你一起看海\nhttps://www.bilibili.com/video/BV1234567890/"
        assert [m["content"] for m in history] == [reply.text]
    else:
        assert history == []


def test_agent_plain_chat_uses_one_call(surf):
    client, _, model = surf
    model.return_value = ChatCompletionResult(text="你好")
    reply = client.portal.call(client.app.state.chat_runtime.handle_user_message, "internal:test", "1", "你好")
    assert reply.text == "你好" and model.await_count == 1


def test_agent_stops_after_three_tools(surf):
    client, _, model = surf
    model.side_effect = lambda *args: ChatCompletionResult(text='<tool>{"watch":[99]}</tool>')
    reply = client.portal.call(client.app.state.chat_runtime.handle_user_message, "qq:100:private:1", "1", "看视频")
    assert model.await_count == 4 and "<tool>" not in reply.text
    assert "次数已用完" in model.await_args.args[1].messages[-1]["content"]


def test_agent_timer_does_not_block_outbound_queue(surf):
    client, plugin, model = surf

    async def check():
        started = asyncio.Event()

        async def hold(*args):
            started.set()
            await asyncio.sleep(10)
            return ChatCompletionResult(text="<skip/>")

        model.side_effect = hold
        plugin.on_user_message(plugin.context, PluginEvent(name="on_user_message", conversation_id="qq:1:private:2"))
        plugin.due = 0
        plugin.context.schedule_interval("surf", 1, plugin.check_idle)
        await asyncio.wait_for(started.wait(), 4)
        await asyncio.wait_for(client.app.state.action_executor.queue.join(), 1)

    client.portal.call(check)
