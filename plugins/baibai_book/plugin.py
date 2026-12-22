from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import math
import re
import struct
import time
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse
from uuid import uuid4

import httpx
from sqlalchemy import func, select, update

from catgirl.database import (
    ChatMessage,
    Character,
    ConfigurationPreset,
    Conversation,
    PluginInstallation,
    PresetWorldBook,
    UserPersona,
    WorldBook,
    WorldBookEntry,
)
from catgirl.media import ensure_history_content_safe
from catgirl.plugins import PluginAction, PluginEvent, PluginResult
from catgirl.plugins.file_memory import FileMemoryStore


SCHEMA_VERSION = 1
EVENT_REVISION_KEY = "revision"
BAIBAI_PROMPT_PREFIX = "baibai_book_"
MEMORY_OWNER_PREFIX = "character:"
WAKE_GREETING_PROMPT = "你刚刚睡醒。请根据自身人设自然地向{{user}}问候。"
PENDING_REPLY_PROMPT = "以下是{{user}}在你休息期间发来的消息。结合时间顺序统一回复。"
LEGACY_WAKE_GREETING_PROMPTS = {
    "你刚刚睡醒。请按照当前人设自然地向用户问候，不要提及这条系统提示。",
    "你刚刚睡醒。请按照当前人设自然地向用户问候。",
}
LEGACY_PENDING_REPLY_PROMPTS = {
    "以下是用户在你休息期间发来的消息。请结合时间顺序统一回复，不要声称自己实时看到了这些消息。",
    "以下是用户在你休息期间发来的消息，结合时间顺序统一回复。",
}


def _register_history_filter_internal_action() -> None:
    # Older frozen hosts enqueue hook-local actions without recognizing this kind.
    try:
        from catgirl.action_executor import ActionExecutor
    except ImportError:
        return
    internal_actions = getattr(ActionExecutor, "INTERNAL_ACTIONS", None)
    if isinstance(internal_actions, set):
        internal_actions.add("history_filter")


def _migrate_legacy_host_sleep_prompts(context) -> None:
    # The older frozen host already reports good_night 1.0.0, so version-based migration cannot run.
    with _database(context).session_factory() as session:
        stored = session.get(PluginInstallation, "good_night")
        if stored is None:
            return
        settings = dict(stored.settings or {})
        changed = False
        if settings.get("wake_greeting_prompt") in LEGACY_WAKE_GREETING_PROMPTS:
            settings["wake_greeting_prompt"] = WAKE_GREETING_PROMPT
            changed = True
        if settings.get("pending_reply_prompt") in LEGACY_PENDING_REPLY_PROMPTS:
            settings["pending_reply_prompt"] = PENDING_REPLY_PROMPT
            changed = True
        if changed:
            stored.settings = settings
            session.commit()


def _now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _global_state(value: Any) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    if source.get("bridge_schema_version") != SCHEMA_VERSION:
        source = {}
    return {
        "bridge_schema_version": SCHEMA_VERSION,
        "extension_settings": deepcopy(source.get("extension_settings") or {}),
        "vectors": deepcopy(source.get("vectors") or {}),
        "updated_at": str(source.get("updated_at") or ""),
    }


def _conversation_state(value: Any) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    if source.get("bridge_schema_version") != SCHEMA_VERSION:
        source = {}
    return {
        "bridge_schema_version": SCHEMA_VERSION,
        "chat_metadata": deepcopy(source.get("chat_metadata") or {}),
        "message_state": deepcopy(source.get("message_state") or {}),
        "extension_prompts": deepcopy(source.get("extension_prompts") or {}),
        "generation_gate": deepcopy(source.get("generation_gate")) if isinstance(source.get("generation_gate"), dict) else None,
        EVENT_REVISION_KEY: max(0, int(source.get(EVENT_REVISION_KEY) or 0)),
        "updated_at": str(source.get("updated_at") or ""),
    }


def _touch(state: dict[str, Any]) -> dict[str, Any]:
    state[EVENT_REVISION_KEY] = int(state.get(EVENT_REVISION_KEY) or 0) + 1
    state["updated_at"] = _now()
    return state


def _database(context):
    return context._manager.database


def _legacy_memory_record_path(context, conversation_id: str) -> Path:
    raw = str(conversation_id or "").strip()
    if not raw:
        raise ValueError("聊天记录 ID 为空")
    readable = re.sub(r"[^A-Za-z0-9._-]+", "_", raw).strip("._")[:72] or "conversation"
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()[:12]
    return Path(context.plugin_path) / "memory_records" / f"{readable}-{digest}.json"


def _empty_memory_document() -> dict[str, Any]:
    return {
        "memory": {},
        "leaves": {},
        "prompts": {},
    }


def _normalize_memory_document(value: Any) -> dict[str, Any]:
    source = value if isinstance(value, dict) else {}
    return {
        "memory": deepcopy(source.get("memory") or {}) if isinstance(source.get("memory"), dict) else {},
        "leaves": deepcopy(source.get("leaves") or {}) if isinstance(source.get("leaves"), dict) else {},
        "prompts": deepcopy(source.get("prompts") or {}) if isinstance(source.get("prompts"), dict) else {},
    }


def _memory_store(context) -> FileMemoryStore:
    return FileMemoryStore(
        Path(context.memory_path),
        default_factory=_empty_memory_document,
        normalize=_normalize_memory_document,
    )


def _memory_owner_id(character_id: str) -> str:
    normalized = str(character_id or "").strip()
    if not normalized:
        raise ValueError("当前没有绑定角色")
    return f"{MEMORY_OWNER_PREFIX}{normalized}"


def _memory_name_for_character(character_name: str) -> str:
    normalized = str(character_name or "").strip()
    return f"{normalized}·记忆" if normalized else "记忆"


def _character_identity(context, character_id: str = "") -> tuple[str, str, str]:
    requested_id = str(character_id or "").strip()
    with _database(context).session_factory() as session:
        if requested_id:
            character = session.get(Character, requested_id)
        else:
            character, _persona, _preset = _active_profile(session)
        if character is None:
            raise ValueError("角色卡不存在" if requested_id else "当前预设没有绑定角色")
        resolved_id = str(character.id)
        character_name = str(character.name or "当前角色")
    return _memory_owner_id(resolved_id), resolved_id, character_name


def _select_active_character(context, character_id: str) -> tuple[str, str, str]:
    owner_id, resolved_id, character_name = _character_identity(context, character_id)
    with _database(context).session_factory() as session:
        preset = session.scalar(
            select(ConfigurationPreset).where(ConfigurationPreset.is_active.is_(True)).limit(1)
        )
        if preset is None:
            raise ValueError("当前没有生效的组合预设")
        preset.character_id = resolved_id
        session.commit()
    return owner_id, resolved_id, character_name


def _next_memory_name(store: FileMemoryStore, character_name: str = "") -> str:
    base = _memory_name_for_character(character_name)
    names = {
        str(item.get("name") or "").strip()
        for item in store.overview().get("memories") or []
        if isinstance(item, dict)
    }
    if base not in names:
        return base
    index = 2
    while f"{base}{index}" in names:
        index += 1
    return f"{base}{index}"


def _create_unbound_memory(
    store: FileMemoryStore,
    *,
    name: str,
    state: dict[str, Any] | None = None,
) -> tuple[str, dict[str, Any]]:
    temporary_owner = f"unbound:{uuid4().hex}"
    memory_id, document = store.create_and_bind(
        temporary_owner,
        name=name,
        state=state,
        automatic_name=False,
    )
    store.unbind(temporary_owner)
    return memory_id, document


def _bind_memory_to_character(context, character_id: str, memory_id: str) -> dict[str, Any]:
    store = _memory_store(context)
    owner_id, _resolved_id, _character_name = _character_identity(context, character_id)
    store.read(memory_id)
    overview = store.overview()
    for binding_id, bound_memory_id in overview.get("bindings", {}).items():
        if (
            str(binding_id).startswith(MEMORY_OWNER_PREFIX)
            and str(binding_id) != owner_id
            and str(bound_memory_id) == memory_id
        ):
            store.unbind(str(binding_id))
    return store.bind(owner_id, memory_id)


def _legacy_memory_candidate(context, preferred_conversation_id: str = "") -> str | None:
    store = _memory_store(context)
    overview = store.overview()
    bindings = overview.get("bindings") if isinstance(overview.get("bindings"), dict) else {}
    valid_memory_ids = {
        str(item.get("id") or "")
        for item in overview.get("memories") or []
        if isinstance(item, dict)
    }
    candidates: list[str] = []
    preferred = str(preferred_conversation_id or "").strip()
    if preferred:
        candidates.append(preferred)
    with _database(context).session_factory() as session:
        conversations = list(
            session.scalars(
                select(Conversation).order_by(
                    Conversation.is_active.desc(),
                    Conversation.updated_at.desc(),
                    Conversation.created_at.desc(),
                )
            ).all()
        )
    candidates.extend(str(item.id) for item in conversations)
    candidates.extend(
        str(binding_id)
        for binding_id in bindings
        if not str(binding_id).startswith(MEMORY_OWNER_PREFIX)
    )
    for binding_id in dict.fromkeys(candidates):
        memory_id = str(bindings.get(binding_id) or "")
        if memory_id in valid_memory_ids:
            return memory_id
    return None


def _ensure_character_memory(
    context,
    *,
    character_id: str = "",
    preferred_conversation_id: str = "",
    initial_state: dict[str, Any] | None = None,
) -> tuple[str, str, str, str]:
    store = _memory_store(context)
    owner_id, resolved_id, character_name = _character_identity(context, character_id)
    memory_id = store.bound_memory_id(owner_id)
    if not memory_id:
        memory_id = _legacy_memory_candidate(context, preferred_conversation_id)
        if memory_id:
            store.bind(owner_id, memory_id)
            metadata = next(
                (
                    item
                    for item in store.overview().get("memories") or []
                    if isinstance(item, dict) and str(item.get("id") or "") == memory_id
                ),
                {},
            )
            if metadata.get("automatic_name"):
                store.rename(memory_id, _next_memory_name(store, character_name))
        elif initial_state is None:
            memory_id, _document = store.ensure_bound(
                owner_id, name=_next_memory_name(store, character_name)
            )
        else:
            memory_id, _document = store.create_and_bind(
                owner_id,
                name=_next_memory_name(store, character_name),
                state=initial_state,
                automatic_name=False,
            )
    return owner_id, memory_id, resolved_id, character_name


def _empty_or_dynamic_memory(document: dict[str, Any]) -> bool:
    normalized = _normalize_memory_document(document)
    if normalized["memory"] or normalized["leaves"]:
        return False
    meaningful_prompts = {
        key: value
        for key, value in normalized["prompts"].items()
        if key != "baibai_book_time_tag"
        and isinstance(value, dict)
        and str(value.get("content") or "").strip()
    }
    return not meaningful_prompts


def _reconcile_memories(context) -> dict[str, Any]:
    store = _memory_store(context)
    with _database(context).session_factory() as session:
        characters = list(session.scalars(select(Character)).all())
    character_names = {
        _memory_owner_id(str(character.id)): str(character.name or "当前角色")
        for character in characters
    }
    store.reconcile(set(character_names))
    overview = store.overview()
    bindings = overview.get("bindings") if isinstance(overview.get("bindings"), dict) else {}
    for memory in overview.get("memories") or []:
        if not isinstance(memory, dict):
            continue
        memory_id = str(memory.get("id") or "")
        bound_characters = [
            {
                "id": owner_id.removeprefix(MEMORY_OWNER_PREFIX),
                "name": character_names[owner_id],
            }
            for owner_id, bound_memory_id in bindings.items()
            if owner_id in character_names and str(bound_memory_id) == memory_id
        ]
        memory["bound_characters"] = bound_characters
        memory["bound_count"] = len(bound_characters)
    return overview


def _load_memory_document(context, conversation_id: str) -> dict[str, Any]:
    _owner_id, memory_id, _character_id, _character_name = _ensure_character_memory(
        context,
        preferred_conversation_id=conversation_id,
    )
    return _memory_store(context).read(memory_id)


def _save_memory_document(context, conversation_id: str, document: dict[str, Any]) -> str:
    _owner_id, memory_id, _character_id, _character_name = _ensure_character_memory(
        context,
        preferred_conversation_id=conversation_id,
    )
    _memory_store(context).write(memory_id, document)
    return memory_id


def _startup_import_path(context) -> Path:
    return Path(context.plugin_path) / ".startup-memory-import.json"


def _archive_startup_import(context, source: Path) -> Path:
    archive_dir = Path(context.plugin_path) / "memory_records" / "import_archive"
    archive_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    target = archive_dir / f"dataTable_memory.original-{stamp}-{uuid4().hex[:8]}.json"
    source.replace(target)
    return target


def _conversation_id(context, payload: dict[str, Any], *, required: bool = True) -> str:
    value = str(payload.get("conversation_id") or "").strip()
    if value:
        return value
    with _database(context).session_factory() as session:
        row = session.scalar(
            select(Conversation)
            .where(Conversation.is_active.is_(True))
            .order_by(Conversation.updated_at.desc())
            .limit(1)
        )
        if row is not None:
            return row.id
    if required:
        raise ValueError("当前没有聊天记录")
    return ""


def _route_label(route: str) -> str:
    parts = route.split(":")
    if len(parts) == 4 and parts[0] == "qq":
        return ("私聊" if parts[2] == "private" else "群聊") + f" · {parts[3]}"
    return route


def _active_profile(session) -> tuple[Character | None, UserPersona | None, ConfigurationPreset | None]:
    preset = session.scalar(
        select(ConfigurationPreset).where(ConfigurationPreset.is_active.is_(True)).limit(1)
    )
    character = session.get(Character, preset.character_id) if preset and preset.character_id else None
    persona = session.get(UserPersona, preset.user_persona_id) if preset and preset.user_persona_id else None
    return character, persona, preset


def _ordered_values(value: Any) -> list[Any]:
    if not isinstance(value, dict):
        return []

    def key(item: tuple[Any, Any]) -> tuple[int, str]:
        raw = str(item[0])
        return (int(raw), raw) if raw.isdigit() else (2**31 - 1, raw)

    return [item for _, item in sorted(value.items(), key=key)]


def _data_table_rows(document: dict[str, Any], table_id: str) -> list[dict[str, str]]:
    tables = document.get("tables")
    if not isinstance(tables, dict):
        raise ValueError("文件缺少 tables 对象")
    table = tables.get(table_id)
    if not isinstance(table, dict):
        raise ValueError(f"文件缺少表 {table_id}")
    rows = table.get("rows")
    if not isinstance(rows, dict):
        raise ValueError(f"表 {table_id} 的 rows 无效")
    return [
        {str(key): str(value or "").strip() for key, value in row.items()}
        for row in _ordered_values(rows)
        if isinstance(row, dict)
    ]


def _join_memory_fields(parts: list[tuple[str, str]]) -> str:
    return "；".join(f"{label}：{value}" for label, value in parts if value)


def _convert_data_table_memory(document: dict[str, Any], source_name: str = "dataTable_memory.json") -> dict[str, Any]:
    if int(document.get("schema_version") or 0) != 2:
        raise ValueError("仅支持 schema_version 为 2 的 dataTable_memory JSON")

    traits = _data_table_rows(document, "1")
    social = _data_table_rows(document, "2")
    events = _data_table_rows(document, "4")
    possessions = _data_table_rows(document, "5")

    social_by_name = {row.get("0", ""): row for row in social if row.get("0")}
    npcs: list[dict[str, Any]] = []
    seen_names: set[str] = set()
    for row in [*traits, *social]:
        name = row.get("0", "")
        if not name or name in seen_names:
            continue
        seen_names.add(name)
        trait = next((item for item in traits if item.get("0") == name), {})
        relation = social_by_name.get(name, {})
        npc: dict[str, Any] = {
            "name": name,
            "important": True,
            "follow": False,
        }
        if trait.get("1"):
            npc["desc"] = trait["1"]
        if trait.get("2"):
            npc["personality"] = trait["2"]
        if trait.get("3"):
            npc["title"] = trait["3"]
        ties = _join_memory_fields(
            [
                ("爱好", trait.get("4", "")),
                ("喜欢", trait.get("5", "")),
                ("住所", trait.get("6", "")),
                ("其他", trait.get("7", "")),
            ]
        )
        if ties:
            npc["ties"] = ties
        relation_text = _join_memory_fields(
            [
                ("关系", relation.get("1", "")),
                ("态度", relation.get("2", "")),
                ("好感", relation.get("3", "")),
            ]
        )
        if relation_text:
            npc["relation"] = relation_text
        npcs.append(npc)

    item_rows = []
    for row in possessions:
        name = row.get("2", "")
        if not name:
            continue
        item_rows.append(
            {
                "name": name,
                "desc": _join_memory_fields(
                    [
                        ("拥有人", row.get("0", "")),
                        ("描述", row.get("1", "")),
                        ("重要原因", row.get("3", "")),
                    ]
                ),
                "qty": 1,
                "carried": True,
            }
        )

    delta: dict[str, Any] = {}
    if npcs:
        delta["npcs"] = {"add": npcs}
    if item_rows:
        delta["items"] = {"add": item_rows}

    history_lines: list[str] = []
    for row in events:
        event_text = " ".join(row.get("1", "").split())
        if not event_text:
            continue
        event_date = row.get("2", "").strip()
        if not event_date:
            raise ValueError("历史事件存在缺少日期的记录")
        history_lines.append(f"{event_date}：{event_text}")
    if not history_lines:
        raise ValueError("历史事件表没有可导入的日期与事件")
    history_summary = "\n".join(history_lines)
    import_id = uuid4().hex
    now_ms = int(time.time() * 1000)
    summary = {
        "id": f"sum_seed_{import_id}",
        "text": history_summary,
        "level": 2,
        "createdAt": now_ms,
        "auto": False,
        "timeStart": next((row.get("2") for row in events if row.get("1") and row.get("2")), None),
        "timeEnd": next((row.get("2") for row in reversed(events) if row.get("1") and row.get("2")), None),
        "childIds": [],
        "imported": True,
    }
    counts = {
        "spacetime": 0,
        "characters": len(npcs),
        "plans": 0,
        "events": len(history_lines),
        "items": len(item_rows),
    }
    return {
        "id": import_id,
        "source_name": Path(source_name or "dataTable_memory.json").name,
        "imported_at": _now(),
        "delta": delta,
        "summary": summary,
        "counts": counts,
    }


def _replace_seed_macros(text: str, user_name: str, character_name: str) -> str:
    replacements = {
        "{{user}}": user_name,
        "<user>": user_name,
        "<USER>": user_name,
        "{{char}}": character_name,
        "<char>": character_name,
        "<BOT>": character_name,
    }
    for marker, value in replacements.items():
        text = text.replace(marker, value)
    return text


def _seed_state_prompt(delta: dict[str, Any]) -> str:
    lines = ["[柏宝书人物与物品]", "以下内容只用于保持人物和物品连续，不要逐项复述。"]
    npcs = (delta.get("npcs") or {}).get("add") or []
    if npcs:
        lines.append("角色档案：")
        for npc in npcs:
            details = _join_memory_fields(
                [
                    ("身份", str(npc.get("title") or "")),
                    ("身体特征", str(npc.get("desc") or "")),
                    ("性格", str(npc.get("personality") or "")),
                    ("关系", str(npc.get("relation") or "")),
                    ("补充", str(npc.get("ties") or "")),
                ]
            )
            lines.append(f"- {npc.get('name', '')}：{details}")
    items = (delta.get("items") or {}).get("add") or []
    if items:
        lines.append("重要物品：")
        lines.extend(f"- {item.get('name', '')}：{item.get('desc', '')}" for item in items)
    return "\n".join(lines)


def _public_import_status(item: Any, *, character: Character | None = None) -> dict[str, Any]:
    if not isinstance(item, dict):
        return {
            "pending": False,
            "character_id": character.id if character else None,
            "character_name": character.name if character else "当前角色",
        }
    return {
        "pending": True,
        "id": str(item.get("id") or ""),
        "source_name": str(item.get("source_name") or "dataTable_memory.json"),
        "imported_at": str(item.get("imported_at") or ""),
        "counts": deepcopy(item.get("counts") or {}),
        "character_id": character.id if character else None,
        "character_name": character.name if character else "当前角色",
    }


def _startup_import(context) -> dict[str, Any] | None:
    path = _startup_import_path(context)
    if not path.is_file():
        return None
    try:
        document = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"启动记忆导入文件无效：{exc}") from exc
    if not isinstance(document, dict):
        raise ValueError("启动记忆导入文件根节点必须是对象")
    return _convert_data_table_memory(document, path.name)


def _migrate_legacy_memory_state(
    context,
    conversation_id: str,
    state: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, Any]]:
    store = _memory_store(context)
    legacy_path = _legacy_memory_record_path(context, conversation_id)
    legacy_document = _empty_memory_document()
    if legacy_path.is_file():
        try:
            legacy_document = _normalize_memory_document(
                json.loads(legacy_path.read_text(encoding="utf-8"))
            )
        except (OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"柏宝书记忆文件损坏：{legacy_path.name}：{exc}") from exc
    owner_id, _character_id, _character_name = _character_identity(context)
    memory_id = store.bound_memory_id(owner_id)
    has_legacy_state = (
        isinstance(state["chat_metadata"].get("baibai_book"), dict)
        or any(key.startswith(BAIBAI_PROMPT_PREFIX) for key in state["extension_prompts"])
        or any(
            isinstance(saved, dict)
            and isinstance(saved.get("extra"), dict)
            and isinstance(saved["extra"].get("bbs_leaf"), dict)
            for saved in state["message_state"].values()
        )
    )
    if not memory_id:
        legacy_candidate = _legacy_memory_candidate(context, conversation_id)
        if legacy_candidate or not _empty_or_dynamic_memory(legacy_document) or has_legacy_state:
            _owner_id, memory_id, _character_id, _character_name = _ensure_character_memory(
                context,
                preferred_conversation_id=conversation_id,
                initial_state=legacy_document,
            )
        else:
            return _empty_memory_document(), state
    document = store.read(memory_id)
    document_changed = False
    if not _empty_or_dynamic_memory(legacy_document):
        for section in ("memory", "leaves", "prompts"):
            if not document[section] and legacy_document[section]:
                document[section] = deepcopy(legacy_document[section])
                document_changed = True
    state_changed = False

    metadata = state["chat_metadata"]
    legacy_memory = metadata.pop("baibai_book", None)
    if isinstance(legacy_memory, dict):
        if not document["memory"]:
            document["memory"] = deepcopy(legacy_memory)
            document_changed = True
        state_changed = True

    for message_id, saved in list(state["message_state"].items()):
        if not isinstance(saved, dict):
            continue
        extra = saved.get("extra")
        if not isinstance(extra, dict) or not isinstance(extra.get("bbs_leaf"), dict):
            continue
        document["leaves"].setdefault(message_id, deepcopy(extra["bbs_leaf"]))
        extra = deepcopy(extra)
        extra.pop("bbs_leaf", None)
        saved["extra"] = extra
        document_changed = True
        state_changed = True

    for key in list(state["extension_prompts"]):
        if not key.startswith(BAIBAI_PROMPT_PREFIX):
            continue
        prompt = state["extension_prompts"].pop(key)
        if isinstance(prompt, dict):
            document["prompts"].setdefault(key, deepcopy(prompt))
            document_changed = True
        state_changed = True

    if document_changed:
        _save_memory_document(context, conversation_id, document)
    if legacy_path.is_file():
        archive = legacy_path.parent / "legacy_archive"
        archive.mkdir(parents=True, exist_ok=True)
        legacy_path.replace(archive / f"{legacy_path.stem}-{uuid4().hex[:8]}.json")
    if state_changed:
        state = _touch(state)
        context.replace_conversation_state(conversation_id, state)
    return document, state


def _memory_metadata(state: dict[str, Any], document: dict[str, Any]) -> dict[str, Any]:
    metadata = deepcopy(state["chat_metadata"])
    if document["memory"]:
        metadata["baibai_book"] = deepcopy(document["memory"])
    return metadata


def _replace_seed_state(
    document: dict[str, Any],
    delta: dict[str, Any],
) -> None:
    for message_id, leaf in list(document["leaves"].items()):
        if isinstance(leaf, dict) and leaf.get("seed") is True:
            document["leaves"].pop(message_id, None)
    document["memory"]["seedDelta"] = deepcopy(delta)


def _world_books(session, character: Character | None, preset: ConfigurationPreset | None) -> list[dict[str, Any]]:
    selected_ids: set[str] = set()
    if preset is not None:
        selected_ids.update(
            session.scalars(
                select(PresetWorldBook.world_book_id).where(
                    PresetWorldBook.preset_id == preset.id,
                    PresetWorldBook.enabled.is_(True),
                )
            ).all()
        )
    books = list(session.scalars(select(WorldBook).order_by(WorldBook.created_at)).unique())
    output: list[dict[str, Any]] = []
    for book in books:
        scoped = (
            book.id in selected_ids
            or book.scope == "global"
            or (book.scope == "character" and character is not None and book.character_id == character.id)
        )
        if not scoped:
            continue
        entries = sorted(book.entries, key=lambda item: (item.insertion_order, item.uid, item.id))
        output.append(
            {
                "id": book.id,
                "name": book.name,
                "entries": [
                    {
                        "id": entry.id,
                        "world": book.name,
                        "comment": entry.comment,
                        "content": entry.content,
                        "primary_keys": list(entry.primary_keys or []),
                        "secondary_keys": list(entry.secondary_keys or []),
                        "constant": bool(entry.constant),
                        "selective": bool(entry.selective),
                        "selective_logic": int(entry.selective_logic),
                        "enabled": bool(entry.enabled),
                        "insertion_order": int(entry.insertion_order),
                        "position": int(entry.position),
                        "insertion_depth": int(entry.insertion_depth),
                        "role": entry.role,
                        "probability": int(entry.probability),
                        "use_probability": bool(entry.use_probability),
                    }
                    for entry in entries
                ],
            }
        )
    return output


def _signature(
    conversation: Conversation,
    count: int,
    state: dict[str, Any],
    memory_revision: str = "",
) -> str:
    raw = ":".join(
        (
            conversation.id,
            conversation.updated_at.isoformat(),
            str(count),
            str(state.get(EVENT_REVISION_KEY, 0)),
            memory_revision,
        )
    )
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def _bootstrap(context, requested_id: str = "") -> dict[str, Any]:
    global_state = _global_state(context.state)
    with _database(context).session_factory() as session:
        conversations = list(
            session.scalars(
                select(Conversation).order_by(
                    Conversation.is_active.desc(),
                    Conversation.updated_at.desc(),
                    Conversation.created_at.desc(),
                )
            ).all()
        )
        selected = session.get(Conversation, requested_id) if requested_id else None
        if selected is None:
            selected = next((item for item in conversations if item.is_active), None)
        if selected is None and conversations:
            selected = conversations[0]

        character, persona, preset = _active_profile(session)
        pending_status = _public_import_status(_startup_import(context), character=character)
        characters = list(session.scalars(select(Character).order_by(Character.created_at)).all())
        books = _world_books(session, character, preset)
        max_context = int(preset.context_length) if preset is not None else 131072

        if character is not None:
            for item in conversations:
                legacy_state = _conversation_state(context.get_conversation_state(item.id))
                _migrate_legacy_memory_state(context, item.id, legacy_state)
        memory_overview = _reconcile_memories(context)
        memory_by_id = {
            str(item.get("id") or ""): item for item in memory_overview["memories"]
        }
        selected_character_id = str(character.id) if character is not None else ""
        selected_character_name = str(character.name or "当前角色") if character is not None else ""
        selected_owner_id = (
            _memory_owner_id(selected_character_id) if selected_character_id else ""
        )
        selected_memory_id = str(memory_overview["bindings"].get(selected_owner_id) or "")
        selected_memory_revision = str(
            memory_by_id.get(selected_memory_id, {}).get("file_revision") or ""
        )
        selected_memory_document = (
            _memory_store(context).read(selected_memory_id)
            if selected_memory_id
            else _empty_memory_document()
        )

        conversation_rows = []
        for item in conversations:
            count = session.scalar(
                select(func.count(ChatMessage.id)).where(
                    ChatMessage.conversation_id == item.id,
                    ChatMessage.status == "complete",
                    ChatMessage.role.in_(("user", "assistant")),
                )
            ) or 0
            conversation_rows.append(
                {
                    "id": item.id,
                    "external_id": item.external_id,
                    "title": item.title,
                    "label": f"{_route_label(item.external_id)} · {item.title}",
                    "is_active": bool(item.is_active),
                    "message_count": int(count),
                    "updated_at": item.updated_at.isoformat(),
                    "memory_id": selected_memory_id,
                    "memory_name": str(
                        memory_by_id.get(selected_memory_id, {}).get("name") or ""
                    ),
                }
            )

        memory_binding = {
            "memories": memory_overview["memories"],
            "selected_memory_id": selected_memory_id or None,
            "selected_character_id": selected_character_id or None,
            "selected_character_name": selected_character_name or None,
            "characters": [
                {"id": str(item.id), "name": str(item.name or "未命名角色")}
                for item in characters
            ],
        }
        active_index = next(
            (i for i, item in enumerate(characters) if character and item.id == character.id),
            None,
        )

        if selected is None:
            return {
                "conversation": None,
                "conversations": conversation_rows,
                "messages": [],
                "chat_metadata": _memory_metadata(
                    _conversation_state({}),
                    selected_memory_document,
                ),
                "extension_settings": global_state["extension_settings"],
                "characters": [
                    {"id": item.id, "name": item.name, "avatar": item.id}
                    for item in characters
                ],
                "character_id": active_index,
                "user_name": persona.name if persona else "用户",
                "character_name": character.name if character else "当前角色",
                "world_books": books,
                "max_context": max_context,
                "signature": f"empty:{selected_memory_revision}",
                "memory_revision": selected_memory_revision,
                "memory_import": pending_status,
                "memory_binding": memory_binding,
            }

        state = _conversation_state(context.get_conversation_state(selected.id))
        memory_document = selected_memory_document
        message_state = state["message_state"]
        rows = list(
            session.scalars(
                select(ChatMessage)
                .where(
                    ChatMessage.conversation_id == selected.id,
                    ChatMessage.status == "complete",
                    ChatMessage.role.in_(("user", "assistant")),
                )
                .order_by(ChatMessage.position)
            ).all()
        )
        messages = []
        for row in rows:
            saved = message_state.get(row.id) if isinstance(message_state.get(row.id), dict) else {}
            extra = deepcopy(saved.get("extra") or {})
            leaf = memory_document["leaves"].get(row.id)
            if isinstance(leaf, dict):
                extra["bbs_leaf"] = deepcopy(leaf)
            messages.append(
                {
                    "id": row.id,
                    "position": row.position,
                    "role": row.role,
                    "content": str(saved.get("mes") if "mes" in saved else row.content),
                    "is_system": bool(saved.get("is_system", False)),
                    "extra": extra,
                    "created_at": row.created_at.isoformat(),
                }
            )
        return {
            "conversation": next(item for item in conversation_rows if item["id"] == selected.id),
            "conversations": conversation_rows,
            "messages": messages,
            "chat_metadata": _memory_metadata(state, memory_document),
            "generation_gate": state.get("generation_gate"),
            "extension_settings": global_state["extension_settings"],
            "characters": [
                {"id": item.id, "name": item.name, "avatar": item.id}
                for item in characters
            ],
            "character_id": active_index,
            "user_name": persona.name if persona else "用户",
            "character_name": character.name if character else "当前角色",
            "world_books": books,
            "max_context": max_context,
            "signature": _signature(selected, len(rows), state, selected_memory_revision),
            "memory_revision": selected_memory_revision,
            "memory_import": pending_status,
            "memory_binding": memory_binding,
        }


def _role_from_prompt(value: Any) -> str:
    if value in (1, "1", "user"):
        return "user"
    if value in (2, "2", "assistant"):
        return "assistant"
    return "system"


def _hidden_cutoff(context, conversation_id: str, state: dict[str, Any]) -> int:
    message_state = state.get("message_state") or {}
    messages = context.get_conversation_messages(conversation_id, limit=200)
    cutoff = -1
    for message in messages:
        saved = message_state.get(message["id"])
        if not isinstance(saved, dict) or not saved.get("is_system"):
            break
        cutoff = int(message["position"])
    return cutoff


def _float_vector(encoded: str) -> list[float]:
    raw = base64.b64decode(encoded)
    if len(raw) % 4:
        raise ValueError("向量编码无效")
    return list(struct.unpack(f"<{len(raw) // 4}f", raw))


def _cosine(left: list[float], right: list[float]) -> float:
    if len(left) != len(right) or not left:
        return -1.0
    dot = sum(a * b for a, b in zip(left, right))
    ln = math.sqrt(sum(a * a for a in left))
    rn = math.sqrt(sum(b * b for b in right))
    return dot / (ln * rn) if ln and rn else -1.0


def _vector_key(database: str, scope: str) -> str:
    return f"{database}\n{scope}"


class BaiBaiBookBridgePlugin:
    def normalize_state(self, value: dict[str, Any]) -> dict[str, Any]:
        return _global_state(value)

    def on_startup(self, context, _event: PluginEvent) -> PluginResult:
        _register_history_filter_internal_action()
        _migrate_legacy_host_sleep_prompts(context)
        state = _global_state(context.state)
        _startup_import(context)  # 只校验；原文件留在磁盘，等当前角色下一条 QQ 消息导入。
        context.replace_state(state)
        with _database(context).session_factory() as session:
            character, _persona, _preset = _active_profile(session)
            conversations = list(
                session.scalars(
                    select(Conversation).order_by(
                        Conversation.is_active.desc(),
                        Conversation.updated_at.desc(),
                        Conversation.created_at.desc(),
                    )
                ).all()
            )
        if character is not None:
            for conversation in conversations:
                legacy = _conversation_state(context.get_conversation_state(conversation.id))
                _migrate_legacy_memory_state(context, conversation.id, legacy)
        _reconcile_memories(context)
        return PluginResult()

    def on_conversation_created(self, _context, _conversation_id: str) -> None:
        return None

    def on_conversation_deleted(self, context, _conversation_id: str) -> None:
        _reconcile_memories(context)

    def on_conversation_renamed(
        self,
        _context,
        _conversation_id: str,
        _previous_title: str,
    ) -> None:
        return None

    def capture_conversation_snapshot(self, context, conversation_id: str, turn_id: str) -> None:
        owner_id, _memory_id, _character_id, _character_name = _ensure_character_memory(
            context,
            preferred_conversation_id=conversation_id,
        )
        _memory_store(context).capture_snapshot(owner_id, turn_id)

    def restore_conversation_snapshot(self, context, conversation_id: str, turn_id: str) -> None:
        store = _memory_store(context)
        snapshot_path = store.root / "turn_snapshots" / f"{turn_id}.json"
        owner_id = ""
        if snapshot_path.is_file():
            try:
                snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                snapshot = {}
            if isinstance(snapshot, dict):
                owner_id = str(snapshot.get("conversation_id") or "")
        if not owner_id.startswith(MEMORY_OWNER_PREFIX):
            owner_id, _memory_id, _character_id, _character_name = _ensure_character_memory(
                context,
                preferred_conversation_id=conversation_id,
            )
        store.restore_snapshot(owner_id, turn_id)

    def on_user_message(self, context, event: PluginEvent) -> PluginResult:
        record_id = str(event.metadata.get("record_id") or "")
        if record_id:
            _ensure_character_memory(context, preferred_conversation_id=record_id)
            pending = _startup_import(context)
            if pending is not None and self._bind_pending_memory(
                context,
                record_id,
                event.conversation_id,
                pending,
            ):
                _archive_startup_import(context, _startup_import_path(context))
            else:
                state = _conversation_state(context.get_conversation_state(record_id))
                _migrate_legacy_memory_state(context, record_id, state)
        return PluginResult()

    def _bind_pending_memory(
        self,
        context,
        conversation_id: str,
        _route_id: str,
        pending: dict[str, Any],
    ) -> bool:
        with _database(context).session_factory() as session:
            character, persona, _preset = _active_profile(session)

        state = _conversation_state(context.get_conversation_state(conversation_id))
        document, state = _migrate_legacy_memory_state(context, conversation_id, state)
        memory = document["memory"]
        summaries = [item for item in memory.get("summaries") or [] if isinstance(item, dict)]
        old_seed = memory.get("seedInfo") if isinstance(memory.get("seedInfo"), dict) else {}
        old_summary_id = str(old_seed.get("summaryId") or "")
        summaries = [
            item
            for item in summaries
            if str(item.get("id") or "") != old_summary_id and item.get("imported") is not True
        ]

        summary = deepcopy(pending.get("summary") or {})
        summary_id = str(summary.get("id") or f"sum_seed_{uuid4().hex}")
        summary["id"] = summary_id
        user_name = persona.name if persona else "用户"
        character_name = character.name if character else "当前角色"
        summary["text"] = _replace_seed_macros(str(summary.get("text") or ""), user_name, character_name)
        summaries.append(summary)
        memory["version"] = max(3, int(memory.get("version") or 0))
        memory["summaries"] = summaries
        memory["seedInfo"] = {
            "id": str(pending.get("id") or ""),
            "summaryId": summary_id,
            "sourceName": str(pending.get("source_name") or "dataTable_memory.json"),
            "importedAt": str(pending.get("imported_at") or _now()),
            "counts": deepcopy(pending.get("counts") or {}),
        }
        _replace_seed_state(
            document,
            deepcopy(pending.get("delta") or {}),
        )

        history_prompt = str(summary.get("text") or "")
        state_prompt = _replace_seed_macros(
            _seed_state_prompt(deepcopy(pending.get("delta") or {})),
            user_name,
            character_name,
        )
        document["prompts"]["baibai_book_memory_history"] = {
            "key": "baibai_book_memory_history",
            "content": f"[柏宝书总结L2]\n{history_prompt}",
            "position": 1,
            "depth": 9999,
            "role": 0,
        }
        document["prompts"]["baibai_book_memory_state"] = {
            "key": "baibai_book_memory_state",
            "content": state_prompt,
            "position": 1,
            "depth": 2,
            "role": 0,
        }
        _save_memory_document(context, conversation_id, document)
        context.replace_conversation_state(conversation_id, _touch(state))
        return True

    def after_model_response(self, context, event: PluginEvent) -> PluginResult:
        record_id = str(event.metadata.get("record_id") or "")
        if record_id:
            state = _touch(_conversation_state(context.get_conversation_state(record_id)))
            context.replace_conversation_state(record_id, state)
        return PluginResult()

    async def before_prompt_compile(self, context, event: PluginEvent) -> PluginResult:
        record_id = str(event.metadata.get("record_id") or "")
        if not record_id:
            return PluginResult()
        if str(event.metadata.get("source") or "") == "runtime" and self._gate_enabled(context):
            gate_result = await self._wait_for_generation_gate(context, record_id, event.text)
            if gate_result.get("aborted"):
                message = str(gate_result.get("message") or self._backlog_notice())
                return PluginResult(
                    consume=True,
                    actions=[
                        PluginAction(
                            kind="send_text",
                            payload={
                                "conversation_id": event.conversation_id,
                                "text": message,
                                "backlog_notice": not gate_result.get("message"),
                            },
                        )
                    ],
                    metadata={"baibai_generation_aborted": True},
                )
        _ensure_character_memory(context, preferred_conversation_id=record_id)
        state = _conversation_state(context.get_conversation_state(record_id))
        memory_document, state = _migrate_legacy_memory_state(context, record_id, state)
        return self._prompt_result(context, event, state, memory_document)

    def preview_prompt_compile(self, context, event: PluginEvent) -> PluginResult:
        record_id = str(event.metadata.get("record_id") or "")
        if not record_id:
            return PluginResult()
        state = _conversation_state(context.get_conversation_state(record_id))
        memory_document = _empty_memory_document()
        try:
            owner_id, _character_id, _character_name = _character_identity(context)
            store = _memory_store(context)
            memory_id = store.bound_memory_id(owner_id)
            if memory_id:
                memory_document = store.read(memory_id)
        except ValueError:
            pass
        return self._prompt_result(context, event, state, memory_document)

    @staticmethod
    def _prompt_result(
        context,
        event: PluginEvent,
        state: dict[str, Any],
        memory_document: dict[str, Any],
    ) -> PluginResult:
        record_id = str(event.metadata.get("record_id") or "")
        actions: list[PluginAction] = []
        prompts = {**(state.get("extension_prompts") or {}), **memory_document["prompts"]}
        ordered = sorted(
            (
                (stored_key, item)
                for stored_key, item in prompts.items()
                if isinstance(item, dict) and str(item.get("content") or "").strip()
            ),
            key=lambda pair: str(pair[1].get("key") or pair[0]),
        )
        for stored_key, item in ordered:
            key = str(item.get("key") or stored_key)
            actions.append(
                PluginAction(
                    kind="prompt_addition",
                    payload={
                        "conversation_id": event.conversation_id,
                        "source": "baibai_book",
                        "key": key,
                        "position": int(item.get("position") or 0),
                        "depth": int(item.get("depth") or 0),
                        "role": _role_from_prompt(item.get("role")),
                        "content": str(item["content"]),
                    },
                )
            )
        cutoff = _hidden_cutoff(context, record_id, state)
        if cutoff >= 0:
            actions.append(
                PluginAction(kind="history_filter", payload={"exclude_through_position": cutoff})
            )
        return PluginResult(actions=actions)

    @staticmethod
    def _gate_enabled(context) -> bool:
        global_state = _global_state(context.state)
        settings = global_state.get("extension_settings", {}).get("baibai_book")
        if not isinstance(settings, dict):
            return True
        return bool(settings.get("enabled", True)) and bool(settings.get("autoSummaryEnabled", True))

    @staticmethod
    def _backlog_notice() -> str:
        return (
            "【柏宝书】前面存在未完成的楼层摘要，本次生成已停止。"
            "请打开柏宝书，在摘要页逐楼补摘或使用批量补摘；补全后重新发送即可。"
        )

    async def _wait_for_generation_gate(
        self,
        context,
        conversation_id: str,
        input_text: str,
    ) -> dict[str, Any]:
        gate_id = uuid4().hex
        state = _touch(_conversation_state(context.get_conversation_state(conversation_id)))
        state["generation_gate"] = {
            "id": gate_id,
            "status": "pending",
            "input_text": str(input_text or ""),
            "requested_at": _now(),
        }
        context.replace_conversation_state(conversation_id, state)

        started = time.monotonic()
        claimed = False
        while True:
            current = _conversation_state(context.get_conversation_state(conversation_id))
            gate = current.get("generation_gate")
            if not isinstance(gate, dict) or gate.get("id") != gate_id:
                return {"aborted": True, "message": "柏宝书生成闸门状态已失效，本次生成已停止。"}
            status = str(gate.get("status") or "")
            if status == "running":
                claimed = True
            elif status == "resolved":
                result = gate.get("result") if isinstance(gate.get("result"), dict) else {}
                current["generation_gate"] = None
                context.replace_conversation_state(conversation_id, _touch(current))
                if result.get("error"):
                    return {
                        "aborted": True,
                        "message": f"柏宝书摘要拦截失败，本次生成已停止：{str(result['error'])[:300]}",
                    }
                return {"aborted": bool(result.get("aborted"))}

            elapsed = time.monotonic() - started
            if not claimed and elapsed > 6:
                current["generation_gate"] = None
                context.replace_conversation_state(conversation_id, _touch(current))
                return {
                    "aborted": True,
                    "message": "柏宝书界面尚未就绪，本次生成已停止。请保持应用页面打开后重试。",
                }
            if claimed and elapsed > 360:
                current["generation_gate"] = None
                context.replace_conversation_state(conversation_id, _touch(current))
                return {
                    "aborted": True,
                    "message": "柏宝书补摘要等待超时，本次生成已停止。请检查摘要 API 后重试。",
                }
            await asyncio.sleep(0.15)

    async def admin_action(self, context, action: str, payload: dict[str, Any]) -> Any:
        if action in {"bootstrap", "sync"}:
            return _bootstrap(context, str(payload.get("conversation_id") or ""))

        if action == "select-character":
            _owner_id, character_id, _character_name = _select_active_character(
                context,
                str(payload.get("character_id") or "").strip(),
            )
            _reconcile_memories(context)
            return _bootstrap(context, str(payload.get("conversation_id") or ""))

        if action in {
            "create-memory",
            "bind-memory",
            "rename-memory",
            "reset-memory",
            "delete-memory",
        }:
            conversation_id = _conversation_id(context, payload, required=False)
            requested_character_id = str(payload.get("character_id") or "").strip()
            try:
                owner_id, character_id, character_name = _character_identity(
                    context,
                    requested_character_id,
                )
            except ValueError:
                if requested_character_id or action not in {"create-memory", "rename-memory", "delete-memory"}:
                    raise
                owner_id = character_id = character_name = ""
            store = _memory_store(context)
            selected_memory_override = ""
            if action == "create-memory":
                name = _next_memory_name(store, character_name)
                if owner_id:
                    selected_memory_override, _document = store.create_and_bind(
                        owner_id,
                        name=name,
                        automatic_name=False,
                    )
                else:
                    selected_memory_override, _document = _create_unbound_memory(store, name=name)
            elif action == "bind-memory":
                _bind_memory_to_character(
                    context,
                    character_id,
                    str(payload.get("memory_id") or "").strip(),
                )
            elif action == "rename-memory":
                store.rename(
                    str(payload.get("memory_id") or "").strip(),
                    str(payload.get("name") or "").strip()[:160],
                )
            elif action == "reset-memory":
                store.create_and_bind(
                    owner_id,
                    name=_next_memory_name(store, character_name),
                    automatic_name=False,
                )
            else:
                memory_id = str(payload.get("memory_id") or "").strip()
                store.read(memory_id)
                for binding_id, bound_memory_id in list(store.overview()["bindings"].items()):
                    if str(bound_memory_id) == memory_id:
                        store.unbind(str(binding_id))
                store.delete_memory(memory_id)
            _reconcile_memories(context)
            response = _bootstrap(context, conversation_id)
            if selected_memory_override and not owner_id:
                response["memory_binding"]["selected_memory_id"] = selected_memory_override
            return response

        if action == "save-settings":
            state = _global_state(context.state)
            settings = payload.get("extension_settings")
            if not isinstance(settings, dict):
                raise ValueError("全局设置必须是对象")
            state["extension_settings"] = deepcopy(settings)
            state["updated_at"] = _now()
            context.replace_state(state)
            return {"saved": True}

        if action == "memory-import-status":
            with _database(context).session_factory() as session:
                character, _persona, _preset = _active_profile(session)
            return _public_import_status(_startup_import(context), character=character)

        if action == "import-datatable-memory":
            raw = payload.get("content")
            if isinstance(raw, dict):
                document = raw
            else:
                content = str(raw or "")
                if not content.strip():
                    raise ValueError("请选择 dataTable_memory.json")
                if len(content.encode("utf-8")) > 2 * 1024 * 1024:
                    raise ValueError("记忆文件不能超过 2MB")
                try:
                    document = json.loads(content)
                except json.JSONDecodeError as exc:
                    raise ValueError(f"JSON 解析失败：{exc.msg}") from exc
            if not isinstance(document, dict):
                raise ValueError("记忆文件根节点必须是对象")
            converted = _convert_data_table_memory(document, str(payload.get("file_name") or ""))
            with _database(context).session_factory() as session:
                character, _persona, _preset = _active_profile(session)
                conversation_id = _conversation_id(context, payload)
                conversation = session.get(Conversation, conversation_id)
                if conversation is None:
                    raise ValueError("当前聊天记录不存在")
                route_id = conversation.external_id
            if not self._bind_pending_memory(context, conversation_id, route_id, converted):
                raise ValueError("结构化记忆绑定失败")
            return {
                **_public_import_status(None, character=character),
                "imported": True,
                "counts": deepcopy(converted.get("counts") or {}),
            }

        if action == "cancel-datatable-memory":
            with _database(context).session_factory() as session:
                character, _persona, _preset = _active_profile(session)
            path = _startup_import_path(context)
            removed = path.is_file()
            if removed:
                _archive_startup_import(context, path)
            return {**_public_import_status(None, character=character), "removed": removed}

        if action in {"save-chat", "save-metadata", "set-prompt"}:
            owner_id, _, _ = _character_identity(context)
            bound_id = _memory_store(context).bound_memory_id(owner_id)
            if payload.get("memory_id", bound_id) != bound_id:
                raise ValueError("记忆绑定已变更，已停止写入旧页面的内容")
            if not bound_id and (action != "set-prompt" or payload.get("key") == "baibai_book_time_tag"):
                return {"saved": False, "changed": False}

        if action == "save-metadata":
            conversation_id = _conversation_id(context, payload)
            metadata = payload.get("chat_metadata")
            if not isinstance(metadata, dict):
                raise ValueError("聊天元数据必须是对象")
            state = _touch(_conversation_state(context.get_conversation_state(conversation_id)))
            memory_document, state = _migrate_legacy_memory_state(context, conversation_id, state)
            metadata = deepcopy(metadata)
            memory = metadata.pop("baibai_book", None)
            if isinstance(memory, dict):
                memory_document["memory"] = memory
                _save_memory_document(context, conversation_id, memory_document)
            state["chat_metadata"] = metadata
            context.replace_conversation_state(conversation_id, state)
            return {"saved": True, "revision": state[EVENT_REVISION_KEY]}

        if action == "save-chat":
            return self._save_chat(context, payload)

        if action == "set-prompt":
            conversation_id = _conversation_id(context, payload)
            key = str(payload.get("key") or "").strip()
            if not key:
                raise ValueError("提示词槽名称为空")
            state = _conversation_state(context.get_conversation_state(conversation_id))
            content = str(payload.get("content") or "")
            if key.startswith(BAIBAI_PROMPT_PREFIX):
                memory_document, state = _migrate_legacy_memory_state(context, conversation_id, state)
                next_prompt = (
                    {
                        "key": key,
                        "content": content,
                        "position": int(payload.get("position") or 0),
                        "depth": int(payload.get("depth") or 0),
                        "role": payload.get("role", 0),
                    }
                    if content
                    else None
                )
                if memory_document["prompts"].get(key) == next_prompt:
                    return {"saved": True, "changed": False}
                if content:
                    memory_document["prompts"][key] = next_prompt
                else:
                    memory_document["prompts"].pop(key, None)
                _save_memory_document(context, conversation_id, memory_document)
                context.replace_conversation_state(conversation_id, _touch(state))
                return {"saved": True, "changed": True}
            state = _touch(state)
            if content:
                state["extension_prompts"][key] = {
                    "key": key,
                    "content": content,
                    "position": int(payload.get("position") or 0),
                    "depth": int(payload.get("depth") or 0),
                    "role": payload.get("role", 0),
                }
            else:
                state["extension_prompts"].pop(key, None)
            context.replace_conversation_state(conversation_id, state)
            return {"saved": True}

        if action == "claim-gate":
            conversation_id = _conversation_id(context, payload)
            gate_id = str(payload.get("gate_id") or "")
            state = _conversation_state(context.get_conversation_state(conversation_id))
            gate = state.get("generation_gate")
            if not isinstance(gate, dict) or gate.get("id") != gate_id:
                return {"claimed": False}
            gate["status"] = "running"
            gate["claimed_at"] = _now()
            context.replace_conversation_state(conversation_id, _touch(state))
            return {"claimed": True}

        if action == "resolve-gate":
            conversation_id = _conversation_id(context, payload)
            gate_id = str(payload.get("gate_id") or "")
            state = _conversation_state(context.get_conversation_state(conversation_id))
            gate = state.get("generation_gate")
            if not isinstance(gate, dict) or gate.get("id") != gate_id:
                return {"resolved": False}
            gate["status"] = "resolved"
            gate["resolved_at"] = _now()
            gate["result"] = {
                "aborted": bool(payload.get("aborted")),
                "error": str(payload.get("error") or "")[:1000],
            }
            context.replace_conversation_state(conversation_id, _touch(state))
            return {"resolved": True}

        if action == "set-floor-omit":
            conversation_id = _conversation_id(context, payload)
            position = int(payload.get("position"))
            with _database(context).session_factory() as session:
                row = session.scalar(
                    select(ChatMessage).where(
                        ChatMessage.conversation_id == conversation_id,
                        ChatMessage.position == position,
                    )
                )
                if row is None:
                    raise ValueError("楼层不存在")
                content = row.content
                message_id = row.id
            state = _touch(_conversation_state(context.get_conversation_state(conversation_id)))
            saved = state["message_state"].setdefault(message_id, {})
            saved["mes"] = saved.get("mes", content)
            saved["is_system"] = bool(saved.get("is_system", False))
            extra = deepcopy(saved.get("extra") or {})
            if payload.get("omit"):
                extra["bbs_omit"] = True
            else:
                extra.pop("bbs_omit", None)
            saved["extra"] = extra
            context.replace_conversation_state(conversation_id, state)
            return {"saved": True, "omit": bool(extra.get("bbs_omit"))}

        if action == "generate":
            conversation_id = _conversation_id(context, payload)
            messages = payload.get("messages")
            if not isinstance(messages, list):
                raise ValueError("静默生成消息必须是数组")
            return {
                "content": await context.generate_text(
                    conversation_id,
                    messages,
                    max_tokens=max(1, min(int(payload.get("max_tokens") or 8192), 65535)),
                    temperature=max(0.0, min(float(payload.get("temperature") or 1.0), 2.0)),
                )
            }

        if action == "proxy-fetch":
            return await self._proxy_fetch(payload)

        if action == "new-chat":
            return self._new_chat(context, payload)

        if action == "slash":
            return self._slash(context, payload)

        if action == "image-upload":
            return self._image_upload(context, payload)

        if action == "vector":
            return self._vector(context, payload)

        raise ValueError("未知的柏宝书桥接动作")

    def _save_chat(self, context, payload: dict[str, Any]) -> dict[str, Any]:
        conversation_id = _conversation_id(context, payload)
        incoming = payload.get("messages")
        if not isinstance(incoming, list):
            raise ValueError("聊天消息必须是数组")
        state = _touch(_conversation_state(context.get_conversation_state(conversation_id)))
        memory_document, state = _migrate_legacy_memory_state(context, conversation_id, state)
        message_state = state["message_state"]
        previous_leaves = memory_document["leaves"].copy()
        output_ids: list[str] = []
        with _database(context).session_factory() as session:
            conversation = session.get(Conversation, conversation_id)
            if conversation is None:
                raise ValueError("聊天记录不存在")
            last_position = session.scalar(
                select(func.max(ChatMessage.position)).where(
                    ChatMessage.conversation_id == conversation_id
                )
            )
            next_position = (last_position if last_position is not None else -1) + 1
            for item in incoming:
                if not isinstance(item, dict):
                    continue
                message_id = str(item.get("id") or "").strip()
                row = session.get(ChatMessage, message_id) if message_id else None
                content = ensure_history_content_safe(str(item.get("mes") or ""))
                if row is None:
                    message_id = str(uuid4())
                    row = ChatMessage(
                        id=message_id,
                        conversation_id=conversation_id,
                        position=next_position,
                        role="user" if item.get("is_user") else "assistant",
                        content=content,
                        status="complete",
                        source="plugin:baibai_book",
                        message_metadata={},
                    )
                    next_position += 1
                    session.add(row)
                elif row.conversation_id != conversation_id:
                    raise ValueError("消息不属于当前聊天")
                elif content != row.content:
                    row.content = content
                extra = deepcopy(item.get("extra") or {})
                leaf = extra.pop("bbs_leaf", None)
                if isinstance(leaf, dict):
                    memory_document["leaves"][message_id] = leaf
                else:
                    memory_document["leaves"].pop(message_id, None)
                message_state[message_id] = {
                    "mes": content,
                    "is_system": bool(item.get("is_system")),
                    "extra": extra,
                }
                output_ids.append(message_id)
            conversation.updated_at = datetime.now(timezone.utc).replace(tzinfo=None)
            session.commit()
        if memory_document["leaves"] != previous_leaves:
            _save_memory_document(context, conversation_id, memory_document)
        context.replace_conversation_state(conversation_id, state)
        return {"saved": True, "message_ids": output_ids, "revision": state[EVENT_REVISION_KEY]}

    async def _proxy_fetch(self, payload: dict[str, Any]) -> dict[str, Any]:
        url = str(payload.get("url") or "").strip()
        parsed = urlparse(url)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("代理只支持 HTTP/HTTPS 地址")
        method = str(payload.get("method") or "GET").upper()
        if method not in {"GET", "POST", "PUT", "PATCH", "DELETE"}:
            raise ValueError("代理请求方法无效")
        raw_headers = payload.get("headers") if isinstance(payload.get("headers"), dict) else {}
        headers = {
            str(key): str(value)
            for key, value in raw_headers.items()
            if str(key).lower() not in {"host", "content-length", "connection"}
        }
        body = payload.get("body")
        timeout = max(3.0, min(float(payload.get("timeout") or 180), 300.0))
        async with httpx.AsyncClient(follow_redirects=True, timeout=timeout) as client:
            response = await client.request(
                method,
                url,
                headers=headers,
                content=str(body).encode("utf-8") if body is not None else None,
            )
        content = response.content[: 8 * 1024 * 1024]
        return {
            "status": response.status_code,
            "headers": {"content-type": response.headers.get("content-type", "text/plain")},
            "body": base64.b64encode(content).decode("ascii"),
            "base64": True,
        }

    def _new_chat(self, context, payload: dict[str, Any]) -> dict[str, Any]:
        source_id = _conversation_id(context, payload)
        with _database(context).session_factory() as session:
            source = session.get(Conversation, source_id)
            if source is None:
                raise ValueError("源聊天记录不存在")
            session.execute(
                update(Conversation)
                .where(Conversation.external_id == source.external_id)
                .values(is_active=False)
            )
            count = session.scalar(
                select(func.count(Conversation.id)).where(
                    Conversation.external_id == source.external_id
                )
            ) or 0
            target = Conversation(
                id=str(uuid4()),
                channel=source.channel,
                external_id=source.external_id,
                title=f"新记录 {int(count) + 1}",
                is_active=True,
            )
            session.add(target)
            session.commit()
            target_id = target.id
        return _bootstrap(context, target_id)

    def _slash(self, context, payload: dict[str, Any]) -> dict[str, Any]:
        conversation_id = _conversation_id(context, payload)
        command = str(payload.get("command") or "").strip()
        state = _touch(_conversation_state(context.get_conversation_state(conversation_id)))
        match = re.match(r"^/(unhide|hide)\s+(\d+)(?:-(\d+))?", command, re.I)
        if match:
            on = match.group(1).lower() == "hide"
            start = int(match.group(2))
            end = int(match.group(3) or start)
            with _database(context).session_factory() as session:
                rows = list(
                    session.scalars(
                        select(ChatMessage).where(
                            ChatMessage.conversation_id == conversation_id,
                            ChatMessage.position >= start,
                            ChatMessage.position <= end,
                        )
                    ).all()
                )
            for row in rows:
                saved = state["message_state"].setdefault(row.id, {})
                saved["mes"] = saved.get("mes", row.content)
                saved["extra"] = deepcopy(saved.get("extra") or {})
                saved["is_system"] = on
            context.replace_conversation_state(conversation_id, state)
            return {"ok": True}
        if command.lower().startswith("/sendas"):
            text = re.sub(r'^/sendas(?:\s+name="[^"]*")?\s*', "", command, flags=re.I)
            text = text.replace("{{newline}}", "\n")
            if text.split("\n", 1)[0].strip() == "【柏宝书】本次生成已拦截":
                return {"ok": True}
            with _database(context).session_factory() as session:
                position = session.scalar(
                    select(func.max(ChatMessage.position)).where(
                        ChatMessage.conversation_id == conversation_id
                    )
                )
                session.add(
                    ChatMessage(
                        conversation_id=conversation_id,
                        position=(position if position is not None else -1) + 1,
                        role="assistant",
                        content=ensure_history_content_safe(text),
                        status="complete",
                        source="plugin:baibai_book",
                        message_metadata={},
                    )
                )
                session.commit()
            context.replace_conversation_state(conversation_id, state)
            return {"ok": True}
        return {"ok": False}

    def _image_upload(self, context, payload: dict[str, Any]) -> dict[str, Any]:
        encoded = str(payload.get("image") or "")
        fmt = str(payload.get("format") or "webp").lower()
        if fmt not in {"gif", "png", "jpg", "jpeg", "webp"}:
            raise ValueError("图片格式无效")
        raw = base64.b64decode(encoded, validate=True)
        if len(raw) > 3 * 1024 * 1024:
            raise ValueError("图片不能超过 3MB")
        directory = Path(context.plugin_path) / "ui" / "uploads"
        directory.mkdir(parents=True, exist_ok=True)
        name = f"orb_{hashlib.sha256(raw).hexdigest()[:16]}.{fmt}"
        (directory / name).write_bytes(raw)
        return {"path": f"/api/plugins/baibai_book/assets/ui/uploads/{name}"}

    def _vector(self, context, payload: dict[str, Any]) -> dict[str, Any]:
        operation = str(payload.get("operation") or "")
        if operation == "status":
            return {"driver": {"available": True}}
        state = _global_state(context.state)
        vectors = state["vectors"]
        database = str(payload.get("database") or "")
        scope = str(payload.get("scope") or "")
        key = _vector_key(database, scope)
        rows = vectors.setdefault(key, {})

        if operation == "vec/upsert":
            items = payload.get("items") if isinstance(payload.get("items"), list) else []
            for item in items:
                if isinstance(item, dict) and item.get("leafId"):
                    rows[str(item["leafId"])] = deepcopy(item)
            result = {"upserted": len(items)}
        elif operation == "vec/delete":
            ids = {str(item) for item in payload.get("leafIds") or []}
            deleted = sum(1 for item in ids if rows.pop(item, None) is not None)
            result = {"deleted": deleted}
        elif operation == "vec/clear-scope":
            deleted = len(rows)
            vectors.pop(key, None)
            result = {"deleted": deleted}
        elif operation == "vec/reconcile":
            present = {
                str(item.get("leafId")): str(item.get("docHash") or "")
                for item in payload.get("present") or []
                if isinstance(item, dict) and item.get("leafId")
            }
            stale = [leaf_id for leaf_id in rows if leaf_id not in present]
            for leaf_id in stale:
                rows.pop(leaf_id, None)
            missing = [
                leaf_id
                for leaf_id, doc_hash in present.items()
                if leaf_id not in rows or str(rows[leaf_id].get("docHash") or "") != doc_hash
            ]
            result = {"deleted": len(stale), "missing": missing}
        elif operation == "vec/stats":
            scopes = [str(item) for item in payload.get("scopes") or []]
            result = {
                "stats": {
                    item: len(vectors.get(_vector_key(database, item), {}))
                    for item in scopes
                }
            }
        elif operation == "vec/search":
            scopes = [str(item) for item in payload.get("scopes") or []]
            queries = [_float_vector(str(item)) for item in payload.get("queryVectors") or []]
            excluded = {str(item) for item in payload.get("excludeLeafIds") or []}
            top_k = max(1, min(int(payload.get("topK") or 20), 200))
            hits: dict[str, dict[str, Any]] = {}
            for item_scope in scopes:
                for leaf_id, item in vectors.get(_vector_key(database, item_scope), {}).items():
                    if leaf_id in excluded:
                        continue
                    vector = _float_vector(str(item.get("vector") or ""))
                    scores = [_cosine(query, vector) for query in queries]
                    score = max(scores, default=-1.0)
                    query_index = scores.index(score) if scores else -1
                    old = hits.get(leaf_id)
                    if old is None or score > old["similarity"]:
                        hits[leaf_id] = {
                            "leafId": leaf_id,
                            "scope": item_scope,
                            "similarity": score,
                            "queryIndex": query_index,
                            "document": str(item.get("document") or ""),
                            "mesFull": item.get("mesFull"),
                            "storyTime": item.get("storyTime"),
                            "msgIndex": item.get("msgIndex"),
                        }
            result = {
                "results": sorted(hits.values(), key=lambda item: item["similarity"], reverse=True)[:top_k]
            }
        elif operation == "vec/bundle/create":
            source_chat_id = str(payload.get("sourceChatId") or "")
            source_key = _vector_key(database, f"chat:{source_chat_id}")
            source = deepcopy(vectors.get(source_key, {}))
            digest = hashlib.sha256(
                json.dumps(source, ensure_ascii=False, sort_keys=True).encode("utf-8")
            ).hexdigest()
            bundle_scope = f"bundle:{digest}"
            bundle_key = _vector_key(database, bundle_scope)
            reused = bundle_key in vectors
            if not reused:
                vectors[bundle_key] = source
            result = {
                "hash": digest,
                "scope": bundle_scope,
                "copied": len(source),
                "reused": reused,
            }
        else:
            raise ValueError("未知的向量动作")

        state["updated_at"] = _now()
        context.replace_state(state)
        return result


plugin = BaiBaiBookBridgePlugin()
