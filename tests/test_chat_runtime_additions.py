from catgirl.chat_runtime import ChatRuntime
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
