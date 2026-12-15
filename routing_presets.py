"""Routing presets. Mutations operate only on a freshly read, locked profile document."""
from uuid import uuid4


class PresetConflict(ValueError):
    """A different window changed the same resource."""


def resolve_routing_preset(state):
    return next(item for item in state["items"] if item["id"] == state["active"])


def read_presets(data):
    if "routing_presets" not in data:
        return dict(version=0, revision=0, active="default", previous=None, items=[
            dict(id="default", name="默认预设", description="", version=0,
                 instructions=str(data.get("global_routing_instructions") or ""))])
    state = data["routing_presets"]
    try:
        items = state["items"]
        ids = {item["id"] for item in items}
        if (isinstance(items, list) and len(ids) == len(items) and state["active"] in ids
                and (state["previous"] is None or state["previous"] in ids)
                and all(type(n) is int and n >= 0 for n in (state["version"], state["revision"]))
                and all(type(p["version"]) is int and p["id"] and p["name"]
                        and all(isinstance(p[k], str) for k in ("id", "name", "description", "instructions"))
                        for p in items)):
            return state
    except (KeyError, TypeError):
        pass
    raise ValueError("路由预设格式异常，请检查 agent_profiles.json")


def check_version(expected, actual):
    if type(expected) is not int or expected != actual:
        raise PresetConflict("路由设置已在其他窗口更新，请刷新后重试。")


def update_presets(data, text, action):
    state = read_presets(data)
    before = resolve_routing_preset(state)
    old_text = before["instructions"]
    by_id = {p["id"]: p for p in state["items"]}
    if action is None:
        # Compatibility with clients that only know the active instructions.
        action = dict(op="save", id=before["id"], name=before["name"], description=before["description"],
                      expected=before["version"], activate=False)
    if not isinstance(action, dict):
        raise ValueError("预设操作必须是对象")
    op = action.get("op")
    key = action.get("id", "")
    if not isinstance(key, str) or (key and key not in by_id):
        raise ValueError("预设不存在")
    if op != "save":
        check_version(action.get("version"), state["version"])
    if op == "save":
        name, desc = action.get("name"), action.get("description")
        if not isinstance(name, str) or not name.strip() or not isinstance(desc, str):
            raise ValueError("请填写预设名称，描述应为文本")
        if any(p["id"] != key and p["name"].casefold() == name.strip().casefold() for p in by_id.values()):
            raise ValueError("预设名称已存在")
        if type(action.get("activate")) is not bool:
            raise ValueError("请指定是否启用预设")
        if action["activate"]:
            check_version(action.get("revision"), state["revision"])
        check_version(action.get("expected"), by_id[key]["version"] if key else 0)
        if not key:
            key = uuid4().hex
            by_id[key] = dict(id=key, version=0)
            state["items"].append(by_id[key])
        item = by_id[key]
        item.update(name=name.strip(), description=desc.strip(), instructions=text, version=item["version"] + 1)
    elif op == "order":
        ids = action.get("ids")
        if (not isinstance(ids, list) or len(ids) != len(by_id)
                or not all(isinstance(i, str) for i in ids) or set(ids) != set(by_id)):
            raise ValueError("排序必须包含每个预设且不能重复")
        state["items"] = [by_id[i] for i in ids]
    elif op == "delete" and key:
        if key == state["active"]:
            raise ValueError("请先切换到其他预设")
        state["items"].remove(by_id[key])
        if state["previous"] == key:
            state["previous"] = None
    elif op != "activate" or not key:
        raise ValueError("无效的路由预设操作")

    if op == "activate" or (op == "save" and action["activate"]):
        if key != state["active"]:
            state["previous"], state["active"] = state["active"], key
    current = resolve_routing_preset(state)
    if current is not before or current["instructions"] != old_text:
        state["revision"] += 1
    state["version"] += 1
    data["routing_presets"] = state
    # Derived mirror for older Hub versions. Only routing_presets is authoritative.
    data["global_routing_instructions"] = current["instructions"].strip()
