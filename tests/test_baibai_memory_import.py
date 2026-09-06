from __future__ import annotations

import asyncio
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from catgirl.action_executor import ActionExecutor
from catgirl.database import Character, ConfigurationPreset, Conversation, Database, PluginInstallation, UserPersona
from catgirl.plugins import PluginEvent


PLUGIN_PATH = (
    Path(__file__).parents[1]
    / "plugins"
    / "baibai_book"
    / "plugin.py"
)


def load_plugin_module():
    spec = importlib.util.spec_from_file_location("baibai_book_test", PLUGIN_PATH)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_plugin_registers_history_filter_for_older_hosts() -> None:
    module = load_plugin_module()
    original_actions = set(ActionExecutor.INTERNAL_ACTIONS)
    try:
        ActionExecutor.INTERNAL_ACTIONS.discard("history_filter")
        module._register_history_filter_internal_action()
        assert "history_filter" in ActionExecutor.INTERNAL_ACTIONS
    finally:
        ActionExecutor.INTERNAL_ACTIONS.clear()
        ActionExecutor.INTERNAL_ACTIONS.update(original_actions)


def sample_memory() -> dict:
    return {
        "schema_version": 2,
        "tables": {
            "0": {
                "rows": {
                    "0": {
                        "0": "2026-07-24",
                        "1": "白天",
                        "2": "杭州的住处",
                        "3": "小夏、<user>",
                    }
                }
            },
            "1": {
                "rows": {
                    "0": {
                        "0": "小夏",
                        "1": "黑色长发",
                        "2": "外冷内热",
                        "3": "学生",
                        "4": "看电影",
                        "5": "向日葵",
                        "6": "杭州",
                        "7": "重视平等",
                    }
                }
            },
            "2": {
                "rows": {
                    "0": {
                        "0": "小夏",
                        "1": "{{user}}的恋人",
                        "2": "信任但谨慎",
                        "3": "很高",
                    }
                }
            },
            "3": {
                "rows": {
                    "0": {
                        "0": "小夏、<user>",
                        "1": "周末一起做饭",
                        "2": "住处",
                        "3": "本周末",
                    }
                }
            },
            "4": {
                "rows": {
                    "0": {
                        "0": "小夏、{{user}}",
                        "1": "两人在车站重逢",
                        "2": "2026-07-22",
                        "3": "杭州站",
                        "4": "期待",
                    }
                }
            },
            "5": {
                "rows": {
                    "0": {
                        "0": "小夏",
                        "1": "重逢时收到的戒指",
                        "2": "戒指",
                        "3": "纪念重逢",
                    }
                }
            },
        },
    }


def test_converts_data_table_v2_to_baibai_seed() -> None:
    module = load_plugin_module()
    converted = module._convert_data_table_memory(sample_memory(), "dataTable_memory.json")

    assert converted["counts"] == {
        "spacetime": 0,
        "characters": 1,
        "plans": 0,
        "events": 1,
        "items": 1,
    }
    assert set(converted["delta"]) == {"npcs", "items"}
    assert converted["delta"]["npcs"]["add"][0]["name"] == "小夏"
    assert "恋人" in converted["delta"]["npcs"]["add"][0]["relation"]
    assert converted["delta"]["items"]["add"][0]["name"] == "戒指"
    assert converted["summary"]["text"] == "2026-07-22：两人在车站重逢"
    assert "杭州站" not in converted["summary"]["text"]
    assert "期待" not in converted["summary"]["text"]
    assert "周末一起做饭" not in converted["summary"]["text"]
    assert converted["summary"]["level"] == 2
    assert converted["summary"]["imported"] is True
    assert "importedFloorEnd" not in converted["summary"]

    with pytest.raises(ValueError, match="schema_version"):
        module._convert_data_table_memory({"schema_version": 1, "tables": {}}, "bad.json")


class FakeContext:
    def __init__(self, database: Database, state: dict, root: Path):
        self._manager = SimpleNamespace(database=database)
        self._state = state
        self._conversations: dict[str, dict] = {}
        self.plugin_path = root / "plugin"
        self.memory_path = root / "plugin_memory"
        self.plugin_path.mkdir(parents=True)

    @property
    def state(self) -> dict:
        return self._state

    def replace_state(self, state: dict) -> None:
        self._state = state

    def get_conversation_state(self, conversation_id: str) -> dict:
        return self._conversations.get(conversation_id, {})

    def replace_conversation_state(self, conversation_id: str, state: dict) -> None:
        self._conversations[conversation_id] = state

    def get_conversation_messages(self, _conversation_id: str, *, limit: int = 20) -> list[dict]:
        assert limit > 0
        return []


def test_legacy_host_migrates_only_legacy_sleep_prompt_defaults(tmp_path: Path) -> None:
    module = load_plugin_module()
    database = Database(tmp_path / "catgirl.db")
    database.initialize()
    with database.session_factory() as session:
        session.add(
            PluginInstallation(
                plugin_id="good_night",
                settings={
                    "wake_greeting_prompt": "你刚刚睡醒。请按照当前人设自然地向用户问候。",
                    "pending_reply_prompt": "以下是用户在你休息期间发来的消息，结合时间顺序统一回复。",
                    "keywords": "我的自定义关键词",
                },
            )
        )
        session.commit()

    context = FakeContext(database, {}, tmp_path)
    module._migrate_legacy_host_sleep_prompts(context)

    with database.session_factory() as session:
        stored = session.get(PluginInstallation, "good_night")
        assert stored.settings["wake_greeting_prompt"] == module.WAKE_GREETING_PROMPT
        assert stored.settings["pending_reply_prompt"] == module.PENDING_REPLY_PROMPT
        assert stored.settings["keywords"] == "我的自定义关键词"


def active_character_id(database: Database) -> str:
    with database.session_factory() as session:
        preset = session.scalar(
            select(ConfigurationPreset).where(ConfigurationPreset.is_active.is_(True))
        )
        assert preset is not None and preset.character_id
        return str(preset.character_id)


def active_memory_owner(database: Database) -> str:
    return f"character:{active_character_id(database)}"


def active_memory_id(module, context: FakeContext, database: Database) -> str:
    memory_id = module._memory_store(context).bound_memory_id(active_memory_owner(database))
    assert memory_id
    return memory_id


def test_first_qq_message_binds_seed_and_injects_before_first_reply(tmp_path: Path) -> None:
    module = load_plugin_module()
    database = Database(tmp_path / "catgirl.db")
    database.initialize()
    with database.session_factory() as session:
        preset = session.scalar(select(ConfigurationPreset).where(ConfigurationPreset.is_active.is_(True)))
        assert preset is not None
        character = session.get(Character, preset.character_id)
        persona = session.get(UserPersona, preset.user_persona_id)
        assert character is not None and persona is not None
        conversation = Conversation(
            id="record-1",
            channel="onebot",
            external_id="qq:bot:private:10001",
            title="测试",
            is_active=True,
        )
        session.add(conversation)
        session.commit()
        character_id = character.id
        user_name = persona.name

    context = FakeContext(
        database,
        {
            "bridge_schema_version": 1,
            "extension_settings": {},
            "vectors": {},
        },
        tmp_path,
    )
    (context.plugin_path / ".startup-memory-import.json").write_text(
        json.dumps(sample_memory(), ensure_ascii=False),
        encoding="utf-8",
    )
    plugin = module.BaiBaiBookBridgePlugin()

    result = plugin.on_user_message(
        context,
        PluginEvent(
            name="on_user_message",
            conversation_id="qq:bot:private:10001",
            text="在吗",
            metadata={"record_id": "record-1"},
        ),
    )
    assert result.consume is False
    assert not (context.plugin_path / ".startup-memory-import.json").exists()

    state = context.get_conversation_state("record-1")
    assert "baibai_book" not in state["chat_metadata"]
    store = module._memory_store(context)
    memory_id = active_memory_id(module, context, database)
    assert store.overview()["bindings"] == {active_memory_owner(database): memory_id}
    document = store.read(memory_id)
    memory = document["memory"]
    assert memory["seedDelta"]["items"]["add"][0]["name"] == "戒指"
    assert memory["seedDelta"]["npcs"]["add"][0]["name"] == "小夏"
    assert memory["seedInfo"]["sourceName"] == ".startup-memory-import.json"
    assert memory["summaries"][0]["text"] == "2026-07-22：两人在车站重逢"
    assert memory["summaries"][0]["level"] == 2
    assert document["leaves"] == {}

    compiled = asyncio.run(
        plugin.before_prompt_compile(
            context,
            PluginEvent(
                name="before_prompt_compile",
                conversation_id="qq:bot:private:10001",
                text="在吗",
                metadata={"record_id": "record-1", "source": "test"},
            ),
        )
    )
    prompt_text = "\n".join(action.payload["content"] for action in compiled.actions)
    assert "两人在车站重逢" in prompt_text
    assert "戒指" in prompt_text
    assert user_name in prompt_text
    assert "{{user}}" not in prompt_text
    assert "<user>" not in prompt_text
    prompt_actions = {
        action.payload["key"]: action.payload
        for action in compiled.actions
        if action.kind == "prompt_addition"
    }
    assert prompt_actions["baibai_book_memory_history"] == {
        "conversation_id": "qq:bot:private:10001",
        "source": "baibai_book",
        "key": "baibai_book_memory_history",
        "position": 1,
        "depth": 9999,
        "role": "system",
        "content": prompt_actions["baibai_book_memory_history"]["content"],
    }
    assert prompt_actions["baibai_book_memory_state"]["position"] == 1
    assert prompt_actions["baibai_book_memory_state"]["depth"] == 2
    assert prompt_actions["baibai_book_memory_state"]["role"] == "system"


def test_character_without_chat_can_bind_existing_baibai_memory(tmp_path: Path) -> None:
    module = load_plugin_module()
    database = Database(tmp_path / "catgirl.db")
    database.initialize()
    context = FakeContext(
        database,
        {"bridge_schema_version": 1, "extension_settings": {}, "vectors": {}},
        tmp_path,
    )
    plugin = module.BaiBaiBookBridgePlugin()
    store = module._memory_store(context)
    memory_id, _document = module._create_unbound_memory(
        store,
        name="可复用记忆",
        state={
            "memory": {},
            "leaves": {},
            "prompts": {
                "baibai_book_memory_history": {
                    "key": "baibai_book_memory_history",
                    "content": "这段内容来自手动绑定的旧记忆",
                    "position": 1,
                    "depth": 9999,
                    "role": 0,
                }
            },
        },
    )

    character_id = active_character_id(database)
    response = asyncio.run(
        plugin.admin_action(
            context,
            "bind-memory",
            {"character_id": character_id, "memory_id": memory_id},
        )
    )
    assert response["conversation"] is None
    assert response["memory_binding"]["selected_character_id"] == character_id
    assert response["memory_binding"]["selected_memory_id"] == memory_id
    assert store.overview()["bindings"] == {active_memory_owner(database): memory_id}

    with database.session_factory() as session:
        character = Character(name="第二角色")
        session.add(character)
        session.commit()
        second_character_id = character.id
    response = asyncio.run(
        plugin.admin_action(
            context,
            "select-character",
            {"character_id": second_character_id},
        )
    )
    assert response["memory_binding"]["selected_character_id"] == second_character_id
    assert response["memory_binding"]["selected_memory_id"] is None
    response = asyncio.run(
        plugin.admin_action(
            context,
            "bind-memory",
            {"character_id": second_character_id, "memory_id": memory_id},
        )
    )
    assert response["memory_binding"]["selected_memory_id"] == memory_id
    assert store.overview()["bindings"] == {
        f"character:{second_character_id}": memory_id
    }

    compiled = asyncio.run(
        plugin.before_prompt_compile(
            context,
            PluginEvent(
                name="before_prompt_compile",
                conversation_id="manual:b",
                text="继续",
                metadata={"record_id": "record-empty", "source": "test"},
            ),
        )
    )
    assert any(
        action.kind == "prompt_addition"
        and action.payload.get("content") == "这段内容来自手动绑定的旧记忆"
        for action in compiled.actions
    )


def test_startup_migrates_chat_binding_to_character_and_keeps_unbound_memories(
    tmp_path: Path,
) -> None:
    module = load_plugin_module()
    database = Database(tmp_path / "catgirl.db")
    database.initialize()
    with database.session_factory() as session:
        conversation = Conversation(
            id="record-live",
            channel="onebot",
            external_id="qq:bot:private:10001",
            title="新记录 1",
            is_active=True,
        )
        session.add(conversation)
        session.commit()

    context = FakeContext(
        database,
        {"bridge_schema_version": 1, "extension_settings": {}, "vectors": {}},
        tmp_path,
    )
    plugin = module.BaiBaiBookBridgePlugin()
    store = module._memory_store(context)
    rich_id, _document = store.create_and_bind(
        "record-live",
        name="旧聊天记忆",
        state={
            "memory": {"summaries": [{"id": "summary-1", "text": "保留这条总结"}]},
            "leaves": {},
            "prompts": {},
        },
        automatic_name=True,
    )
    empty_bound_id, _ = store.create_and_bind(
        "record-deleted-empty",
        name="空记忆一",
        state={
            "memory": {},
            "leaves": {},
            "prompts": {"baibai_book_time_tag": {"content": "动态时间"}},
        },
    )
    empty_orphan_id, _ = store.create_and_bind(
        "record-temporary",
        name="空记忆二",
        state={
            "memory": {},
            "leaves": {},
            "prompts": {"baibai_book_time_tag": {"content": "动态时间"}},
        },
    )
    store.unbind("record-temporary")

    plugin.on_startup(context, PluginEvent(name="on_startup"))

    overview = store.overview()
    assert overview["bindings"] == {active_memory_owner(database): rich_id}
    assert {item["id"] for item in overview["memories"]} == {
        rich_id,
        empty_bound_id,
        empty_orphan_id,
    }
    assert next(item for item in overview["memories"] if item["id"] == rich_id)[
        "name"
    ].endswith("·记忆")
    assert not list((store.root / "deleted_memories").glob("*.json"))


def test_memory_lifecycle_is_owned_by_character_not_chat(tmp_path: Path) -> None:
    module = load_plugin_module()
    database = Database(tmp_path / "catgirl.db")
    database.initialize()
    with database.session_factory() as session:
        preset = session.scalar(
            select(ConfigurationPreset).where(ConfigurationPreset.is_active.is_(True))
        )
        assert preset is not None
        character = session.get(Character, preset.character_id)
        assert character is not None
        character.name = "AA"
        session.add(
            Conversation(
                id="record-old",
                channel="onebot",
                external_id="qq:bot:private:10001",
                title="旧记录",
                is_active=True,
            )
        )
        session.commit()

    context = FakeContext(
        database,
        {"bridge_schema_version": 1, "extension_settings": {}, "vectors": {}},
        tmp_path,
    )
    plugin = module.BaiBaiBookBridgePlugin()
    store = module._memory_store(context)
    plugin.on_user_message(
        context,
        PluginEvent(
            name="on_user_message",
            conversation_id="qq:bot:private:10001",
            text="开始",
            metadata={"record_id": "record-old"},
        ),
    )
    old_memory_id = active_memory_id(module, context, database)
    assert next(item for item in store.overview()["memories"] if item["id"] == old_memory_id)[
        "name"
    ] == "AA·记忆"
    store.write(
        old_memory_id,
        {
            "memory": {"summaries": [{"id": "l2", "text": "必须保留的旧记忆"}]},
            "leaves": {},
            "prompts": {},
        },
    )
    with database.session_factory() as session:
        session.delete(session.get(Conversation, "record-old"))
        session.add(
            Conversation(
                id="record-replacement",
                channel="onebot",
                external_id="qq:bot:private:10001",
                title="新记录",
                is_active=True,
            )
        )
        session.commit()
    plugin.on_conversation_deleted(context, "record-old")
    plugin.on_conversation_created(context, "record-replacement")
    assert store.overview()["bindings"] == {active_memory_owner(database): old_memory_id}
    assert store.read(old_memory_id)["memory"]["summaries"][0]["text"] == "必须保留的旧记忆"

    character_id = active_character_id(database)
    response = asyncio.run(
        plugin.admin_action(
            context,
            "create-memory",
            {"conversation_id": "record-replacement", "character_id": character_id},
        )
    )
    new_memory_id = response["memory_binding"]["selected_memory_id"]
    names = {item["id"]: item["name"] for item in response["memory_binding"]["memories"]}
    assert names[new_memory_id] == "AA·记忆2"
    assert old_memory_id in names

    with database.session_factory() as session:
        session.delete(session.get(Character, character_id))
        session.commit()
    plugin.on_conversation_deleted(context, "irrelevant")
    overview = store.overview()
    assert overview["bindings"] == {}
    assert {old_memory_id, new_memory_id}.issubset(
        {item["id"] for item in overview["memories"]}
    )


def test_delete_memory_leaves_character_unbound_until_next_message(tmp_path: Path) -> None:
    module = load_plugin_module()
    database = Database(tmp_path / "catgirl.db")
    database.initialize()
    with database.session_factory() as session:
        session.add(
            Conversation(
                id="record-live",
                channel="manual",
                external_id="manual:delete",
                title="删除测试",
                is_active=True,
            )
        )
        session.commit()

    context = FakeContext(
        database,
        {"bridge_schema_version": 1, "extension_settings": {}, "vectors": {}},
        tmp_path,
    )
    plugin = module.BaiBaiBookBridgePlugin()
    plugin.on_user_message(
        context,
        PluginEvent(
            name="on_user_message",
            conversation_id="manual:delete",
            text="开始",
            metadata={"record_id": "record-live"},
        ),
    )
    store = module._memory_store(context)
    old_id = active_memory_id(module, context, database)
    character_id = active_character_id(database)

    response = asyncio.run(
        plugin.admin_action(
            context,
            "delete-memory",
            {
                "conversation_id": "record-live",
                "character_id": character_id,
                "memory_id": old_id,
            },
        )
    )

    assert response["memory_binding"]["selected_memory_id"] is None
    assert store.overview()["bindings"] == {}
    assert old_id not in {item["id"] for item in store.overview()["memories"]}
    assert len(list((store.root / "deleted_memories").glob("*.json"))) == 1

    plugin.on_user_message(
        context,
        PluginEvent(
            name="on_user_message",
            conversation_id="manual:delete",
            text="继续",
            metadata={"record_id": "record-live"},
        ),
    )
    new_id = active_memory_id(module, context, database)
    assert new_id != old_id
    assert next(item for item in store.overview()["memories"] if item["id"] == new_id)[
        "name"
    ].endswith("·记忆")


def test_memory_naming_without_character_and_on_first_character_message(tmp_path: Path) -> None:
    module = load_plugin_module()
    database = Database(tmp_path / "catgirl.db")
    database.initialize()
    with database.session_factory() as session:
        preset = session.scalar(
            select(ConfigurationPreset).where(ConfigurationPreset.is_active.is_(True))
        )
        assert preset is not None
        preset.character_id = None
        for character in list(session.scalars(select(Character)).all()):
            session.delete(character)
        session.commit()

    context = FakeContext(
        database,
        {"bridge_schema_version": 1, "extension_settings": {}, "vectors": {}},
        tmp_path,
    )
    plugin = module.BaiBaiBookBridgePlugin()
    response = asyncio.run(plugin.admin_action(context, "create-memory", {}))
    unbound_id = response["memory_binding"]["selected_memory_id"]
    assert unbound_id
    assert response["memory_binding"]["memories"][0]["name"] == "记忆"
    assert module._memory_store(context).overview()["bindings"] == {}

    with database.session_factory() as session:
        character = Character(name="AA")
        session.add(character)
        session.flush()
        preset = session.scalar(
            select(ConfigurationPreset).where(ConfigurationPreset.is_active.is_(True))
        )
        assert preset is not None
        preset.character_id = character.id
        session.add(
            Conversation(
                id="record-first",
                channel="onebot",
                external_id="qq:bot:private:10001",
                title="第一条记录",
                is_active=True,
            )
        )
        session.commit()

    plugin.on_user_message(
        context,
        PluginEvent(
            name="on_user_message",
            conversation_id="qq:bot:private:10001",
            text="第一句话",
            metadata={"record_id": "record-first"},
        ),
    )
    memory_id = active_memory_id(module, context, database)
    assert memory_id != unbound_id
    assert next(
        item
        for item in module._memory_store(context).overview()["memories"]
        if item["id"] == memory_id
    )["name"] == "AA·记忆"


def test_bootstrap_signature_tracks_manual_memory_file_edits(tmp_path: Path) -> None:
    module = load_plugin_module()
    database = Database(tmp_path / "catgirl.db")
    database.initialize()
    with database.session_factory() as session:
        session.add(
            Conversation(
                id="record-live",
                channel="manual",
                external_id="manual:edit",
                title="手动编辑测试",
                is_active=True,
            )
        )
        session.commit()

    context = FakeContext(
        database,
        {"bridge_schema_version": 1, "extension_settings": {}, "vectors": {}},
        tmp_path,
    )
    plugin = module.BaiBaiBookBridgePlugin()
    plugin.on_user_message(
        context,
        PluginEvent(
            name="on_user_message",
            conversation_id="manual:edit",
            text="开始",
            metadata={"record_id": "record-live"},
        ),
    )
    before = module._bootstrap(context, "record-live")
    store = module._memory_store(context)
    memory_id = active_memory_id(module, context, database)
    store.write(
        memory_id,
        {
            "memory": {
                "version": 3,
                "summaries": [
                    {
                        "id": "manual-l2",
                        "text": "2026-07-28：手动修改后保留",
                        "level": 2,
                        "createdAt": 1,
                        "auto": False,
                        "childIds": [],
                    }
                ],
            },
            "leaves": {},
            "prompts": {},
        },
    )

    after = module._bootstrap(context, "record-live")
    assert after["signature"] != before["signature"]
    assert after["memory_revision"] != before["memory_revision"]
    assert after["chat_metadata"]["baibai_book"]["summaries"][0]["text"] == (
        "2026-07-28：手动修改后保留"
    )


def test_repeated_prompt_refresh_does_not_rewrite_memory_file(tmp_path: Path) -> None:
    module = load_plugin_module()
    database = Database(tmp_path / "catgirl.db")
    database.initialize()
    with database.session_factory() as session:
        session.add(
            Conversation(
                id="record-live",
                channel="manual",
                external_id="manual:prompt",
                title="提示词测试",
                is_active=True,
            )
        )
        session.commit()

    context = FakeContext(
        database,
        {"bridge_schema_version": 1, "extension_settings": {}, "vectors": {}},
        tmp_path,
    )
    plugin = module.BaiBaiBookBridgePlugin()
    plugin.on_conversation_created(context, "record-live")
    payload = {
        "conversation_id": "record-live",
        "key": "baibai_book_memory_history",
        "content": "保持不变的提示词",
        "position": 1,
        "depth": 9999,
        "role": 0,
    }
    first = asyncio.run(plugin.admin_action(context, "set-prompt", payload))
    first_revision = module._memory_store(context).overview()["memories"][0]["file_revision"]
    second = asyncio.run(plugin.admin_action(context, "set-prompt", payload))
    second_revision = module._memory_store(context).overview()["memories"][0]["file_revision"]

    assert first == {"saved": True, "changed": True}
    assert second == {"saved": True, "changed": False}
    assert second_revision == first_revision
