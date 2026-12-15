"""Routing presets. Mutations operate only on a freshly read, locked profile document."""
import ntpath
import time
from uuid import uuid4


def _minutes(value):
    if type(value) is not int or not 1 <= value <= 10080:
        raise ValueError("持续时间必须是 1 到 10080 之间的整数分钟")
    return value


def _directory(path):
    # Match without touching the filesystem (including network drives).
    if not isinstance(path, str) or not path:
        return ""
    if path.startswith("/") and not path.startswith("//"):
        import posixpath
        return posixpath.normpath(path)
    if not ntpath.isabs(path) or not ntpath.splitdrive(path)[0]:
        return ""
    return ntpath.normcase(ntpath.normpath(path))


def _validate_policy(raw, ids):
    if not isinstance(raw, dict):
        raise ValueError("请指定路由策略")
    result = {"fallback_minutes": _minutes(raw.get("fallback_minutes"))}
    for field in ("projects", "sessions", "fallbacks"):
        mapping = raw.get(field)
        if not isinstance(mapping, dict):
            raise ValueError("缺少绑定列表")
        entries = result[field] = {}
        for key, target in mapping.items():
            if not isinstance(key, str) or not isinstance(target, str) or target not in ids:
                raise ValueError("绑定指向未知预设")
            key = _directory(key.strip()) if field == "projects" else key.strip()
            if not key or key in entries or chr(0) in key:
                raise ValueError("绑定重复或无效，项目请使用绝对路径")
            if field == "fallbacks" and (key not in ids or key == target):
                raise ValueError("备用预设必须与来源不同")
            entries[key] = target
    return result


def _live(entry, now):
    return entry is not None and entry["until"] > now


def effective_route(state, cwd="", session_id="", now=None):
    """Resolve at read time. A fallback applies once, never recursively."""
    now = time.time() if now is None else now
    policy = state.get("policy", {})
    key, source = state["active"], "global"
    temp = state.get("temporary")
    if _live(temp, now):
        key, source = temp["id"], "temporary"
    path = _directory(cwd)
    projects = policy.get("projects", {})
    match = max((root for root in projects if path == root or path.startswith(root.rstrip("/") + "/" if root.startswith("/") else ntpath.join(root, ""))),
                key=len, default=None)
    if match:
        key, source = projects[match], "project"
    if session_id in policy.get("sessions", {}):
        key, source = policy["sessions"][session_id], "session"
    fallback = state.get("failovers", {}).get(key)
    if _live(fallback, now):
        key, source = fallback["id"], "fallback"
    item = next(p for p in state["items"] if p["id"] == key)
    return dict(id=key, name=item["name"], source=source, revision=state["revision"],
                instructions=item["instructions"].strip())


def _purge_expired(state, now):
    if not _live(state.get("temporary"), now):
        state.pop("temporary", None)
    if "failovers" in state:
        state["failovers"] = {k: v for k, v in state["failovers"].items() if _live(v, now)}


def visible_presets(state, now=None):
    now = time.time() if now is None else now
    result = state.copy()
    _purge_expired(result, now)
    route = effective_route(result, now=now)
    route.pop("instructions")
    result["effective"] = route
    return result


def quota_fallback(data, route, now=None):
    """Use a frozen dispatch stamp. Ignore late reports and failures on the spare."""
    now = time.time() if now is None else now
    state = read_presets(data)
    policy = state.get("policy", {})
    key = route.get("id")
    target = policy.get("fallbacks", {}).get(key)
    if not target or route.get("source") == "fallback" or route.get("revision") != state["revision"]:
        return False
    if route.get("source") == "temporary" and not _live(state.get("temporary"), now):
        return False
    if _live(state.get("failovers", {}).get(key), now):
        return False
    _purge_expired(state, now)
    state.setdefault("failovers", {})[key] = dict(id=target, until=now + 60 * policy["fallback_minutes"])
    state["version"] += 1
    state["revision"] += 1
    return True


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
            if "policy" in state:
                state["policy"] = _validate_policy(state["policy"], ids)
            for origin, binding in state.get("failovers", {}).items():
                if origin not in ids or binding["id"] not in ids or type(binding["until"]) not in (float, int):
                    raise ValueError("无效的回退配置")
            temp = state.get("temporary")
            if temp is not None and (temp["id"] not in ids or type(temp["until"]) not in (float, int)):
                raise ValueError("无效的临时预设")
            return state
    except (KeyError, TypeError, AttributeError):
        pass
    raise ValueError("路由预设格式异常，请检查 agent_profiles.json")


def check_version(expected, actual):
    if type(expected) is not int or expected != actual:
        raise PresetConflict("路由设置已在其他窗口更新，请刷新后重试。")


def update_presets(data, text, action):
    state = read_presets(data)
    now = time.time()
    _purge_expired(state, now)
    before = resolve_routing_preset(state)
    policy = state.get("policy", {})
    bound = set(policy.get("projects", {}).values()) | set(policy.get("sessions", {}).values())
    bound.update(policy.get("fallbacks", {}))
    bound.update(policy.get("fallbacks", {}).values())
    if state.get("temporary"):
        bound.add(state["temporary"]["id"])
    changed = False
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
    if op == "policy":
        policy = _validate_policy(action.get("policy"), by_id)
        state["policy"] = policy
        state["failovers"] = {k: v for k, v in state.get("failovers", {}).items()
                              if policy["fallbacks"].get(k) == v["id"]}
        changed = True
    elif op == "temporary":
        if key:
            state["temporary"] = dict(id=key, until=now + 60 * _minutes(action.get("minutes")))
        else:
            state.pop("temporary", None)
        changed = True
    elif op == "restore" and key:
        state.get("failovers", {}).pop(key, None)
        changed = True
    elif op == "save":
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
        changed = key in bound and text != item["instructions"]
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
        if key in bound:
            raise ValueError("请先解除项目、会话、回退或临时绑定")
        state["items"].remove(by_id[key])
        if state["previous"] == key:
            state["previous"] = None
    elif op != "activate" or not key:
        raise ValueError("无效的路由预设操作")

    if op == "activate" or (op == "save" and action["activate"]):
        if state.pop("temporary", None) or key in state.get("failovers", {}):
            changed = True
        state.get("failovers", {}).pop(key, None)
        if key != state["active"]:
            state["previous"], state["active"] = state["active"], key
    current = resolve_routing_preset(state)
    if changed or current is not before or current["instructions"] != old_text:
        state["revision"] += 1
    state["version"] += 1
    data["routing_presets"] = state
    # Derived mirror for older Hub versions. Only routing_presets is authoritative.
    data["global_routing_instructions"] = current["instructions"].strip()
