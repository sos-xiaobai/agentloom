"""AgentLoom 使用的轻量 JSON Schema 子集校验器。

刻意只支持一小撮可确定、可移植的关键字，避免引入第三方依赖，也避免作者误以为
某些未实现的关键字（如 ``$ref`` / ``patternProperties`` / ``format``）在生效。

公共 API::

    errors = validate_json_schema(schema)          # 校验 schema 自身是否合法
    errors = validate_instance(value, schema, path="data")  # 校验实例
    ok = is_valid(value, schema)
"""
from __future__ import annotations

import json
import math
import re
from typing import Any

TYPE_NAMES = ("string", "integer", "number", "boolean", "object", "array", "null")
ANNOTATION_KEYS = {"title", "description", "default", "examples", "$schema", "$id", "$comment", "comment"}
ASSERTION_KEYS = {
    "type",
    "properties",
    "required",
    "additionalProperties",
    "enum",
    "const",
    "items",
    "minItems",
    "maxItems",
    "minLength",
    "maxLength",
    "minimum",
    "maximum",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "pattern",
    "minProperties",
    "maxProperties",
    "anyOf",
    "oneOf",
    "allOf",
    "not",
}
SUPPORTED_KEYS = ANNOTATION_KEYS | ASSERTION_KEYS
#: 这些关键字在 schema 中收到但不参与校验；出现在这里是为了未来兼容。
IGNORED_ANNOTATIONS = {"title", "description", "default", "examples", "$schema", "$id", "$comment", "comment"}


def _is_number(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(float(v))


def _is_integer(v: Any) -> bool:
    if isinstance(v, bool):
        return False
    if isinstance(v, int):
        return True
    if isinstance(v, float):
        return math.isfinite(v) and v.is_integer()
    return False


def json_equal(a: Any, b: Any) -> bool:
    """JSON 语义相等（避免 Python 的 True == 1 / False == 0）。"""
    return json.dumps(a, sort_keys=True, ensure_ascii=False, default=str) == json.dumps(
        b, sort_keys=True, ensure_ascii=False, default=str
    )


def _type_of(value: Any) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    if isinstance(value, list):
        return "array"
    if isinstance(value, dict):
        return "object"
    return type(value).__name__


def _matches_type(value: Any, type_name: str) -> bool:
    if type_name == "string":
        return isinstance(value, str)
    if type_name == "integer":
        return _is_integer(value)
    if type_name == "number":
        return _is_number(value)
    if type_name == "boolean":
        return isinstance(value, bool)
    if type_name == "object":
        return isinstance(value, dict)
    if type_name == "array":
        return isinstance(value, list)
    if type_name == "null":
        return value is None
    return False


def _err(path: str, message: str) -> dict[str, str]:
    return {"path": path, "message": message}


def _join(path: str, key: str) -> str:
    if re.match(r"^[A-Za-z_][A-Za-z0-9_]*$", key):
        return f"{path}.{key}"
    return f"{path}[{json.dumps(key, ensure_ascii=False)}]"


def validate_json_schema(schema: Any, *, path: str = "$schema") -> list[dict[str, str]]:
    """校验 schema 自身是否是受支持的子集。返回 ``[{path,message}]``。"""
    errors: list[dict[str, str]] = []
    if not isinstance(schema, dict):
        return [_err(path, "schema 必须是 JSON 对象")]

    for key in schema:
        if key not in SUPPORTED_KEYS:
            errors.append(
                _err(
                    _join(path, str(key)),
                    f"不支持的 JSON Schema 关键字 {key!r}（支持：{', '.join(sorted(SUPPORTED_KEYS))}）",
                )
            )

    if "type" in schema:
        t = schema["type"]
        if isinstance(t, str):
            if t not in TYPE_NAMES:
                errors.append(_err(_join(path, "type"), f"未知类型 {t!r}；允许：{', '.join(TYPE_NAMES)}"))
        elif isinstance(t, list):
            if not t or any(not isinstance(x, str) or x not in TYPE_NAMES for x in t):
                errors.append(_err(_join(path, "type"), f"type 数组只能包含：{', '.join(TYPE_NAMES)}"))
            elif len(set(t)) != len(t):
                errors.append(_err(_join(path, "type"), "type 数组不能有重复项"))
        else:
            errors.append(_err(_join(path, "type"), "type 必须是类型名或类型名数组"))

    if "properties" in schema:
        props = schema["properties"]
        if not isinstance(props, dict):
            errors.append(_err(_join(path, "properties"), "properties 必须是对象"))
        else:
            for name, sub in props.items():
                if not isinstance(name, str):
                    errors.append(_err(_join(path, "properties"), "properties 的键必须是字符串"))
                    continue
                errors.extend(validate_json_schema(sub, path=_join(_join(path, "properties"), name)))

    if "required" in schema:
        req = schema["required"]
        if not isinstance(req, list) or any(not isinstance(x, str) for x in req):
            errors.append(_err(_join(path, "required"), "required 必须是字符串数组"))
        elif len(set(req)) != len(req):
            errors.append(_err(_join(path, "required"), "required 不能有重复项"))

    if "additionalProperties" in schema:
        ap = schema["additionalProperties"]
        if not isinstance(ap, (bool, dict)):
            errors.append(_err(_join(path, "additionalProperties"), "additionalProperties 必须是布尔值或 schema"))
        elif isinstance(ap, dict):
            errors.extend(validate_json_schema(ap, path=_join(path, "additionalProperties")))

    if "enum" in schema:
        enum = schema["enum"]
        if not isinstance(enum, list) or not enum:
            errors.append(_err(_join(path, "enum"), "enum 必须是非空数组"))

    if "items" in schema:
        if not isinstance(schema["items"], dict):
            errors.append(_err(_join(path, "items"), "items 必须是单个 schema 对象（不支持 tuple 形式）"))
        else:
            errors.extend(validate_json_schema(schema["items"], path=_join(path, "items")))

    for key in ("minItems", "maxItems", "minLength", "maxLength", "minProperties", "maxProperties"):
        if key in schema:
            v = schema[key]
            if not _is_integer(v) or v < 0:
                errors.append(_err(_join(path, key), f"{key} 必须是非负整数"))
    for low, high in (("minItems", "maxItems"), ("minLength", "maxLength"), ("minProperties", "maxProperties")):
        if low in schema and high in schema and _is_integer(schema[low]) and _is_integer(schema[high]):
            if schema[low] > schema[high]:
                errors.append(_err(_join(path, high), f"{high} 不能小于 {low}"))
    for key in ("minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum"):
        if key in schema and not _is_number(schema[key]):
            errors.append(_err(_join(path, key), f"{key} 必须是数字"))
    if "minimum" in schema and "maximum" in schema and _is_number(schema["minimum"]) and _is_number(schema["maximum"]):
        if schema["minimum"] > schema["maximum"]:
            errors.append(_err(_join(path, "minimum"), "minimum 不能大于 maximum"))
    if "pattern" in schema:
        if not isinstance(schema["pattern"], str):
            errors.append(_err(_join(path, "pattern"), "pattern 必须是字符串"))
        else:
            try:
                re.compile(schema["pattern"])
            except re.error as exc:
                errors.append(_err(_join(path, "pattern"), f"pattern 不是合法正则：{exc}"))

    for key in ("anyOf", "oneOf", "allOf"):
        if key in schema:
            subs = schema[key]
            if not isinstance(subs, list) or not subs:
                errors.append(_err(_join(path, key), f"{key} 必须是非空 schema 数组"))
            else:
                for i, sub in enumerate(subs):
                    errors.extend(validate_json_schema(sub, path=f"{_join(path, key)}[{i}]"))
    if "not" in schema:
        errors.extend(validate_json_schema(schema["not"], path=_join(path, "not")))

    return errors


def validate_instance(value: Any, schema: Any, *, path: str = "$", depth: int = 0) -> list[dict[str, str]]:
    """校验实例；返回 ``[{path,message}]``。调用前请用 validate_json_schema 验证 schema。"""
    if depth > 64:
        return [_err(path, "schema 递归嵌套过深")]
    if not isinstance(schema, dict):
        return [_err(path, "schema 必须是对象")]
    errors: list[dict[str, str]] = []

    if "type" in schema:
        t = schema["type"]
        allowed_types = [t] if isinstance(t, str) else t
        if not any(_matches_type(value, name) for name in allowed_types):
            errors.append(
                _err(path, f"类型应为 {'|'.join(allowed_types)}，实际为 {_type_of(value)}")
            )
            # 类型不对时继续检查 enum/const 仍有意义（例如 union 中的错误提示），
            # 但对象/数组专属关键字不再展开，避免噪音。
            _check_scalars(value, schema, path, errors)
            return errors

    _check_scalars(value, schema, path, errors)

    if isinstance(value, dict):
        if "required" in schema and isinstance(schema["required"], list):
            for name in schema["required"]:
                if name not in value:
                    errors.append(_err(_join(path, name), f"缺少必填字段 {name!r}"))
        props = schema.get("properties") if isinstance(schema.get("properties"), dict) else {}
        for name, sub in props.items():
            if name in value:
                errors.extend(validate_instance(value[name], sub, path=_join(path, name), depth=depth + 1))
        ap = schema.get("additionalProperties", True)
        for name, sub_value in value.items():
            if name in props:
                continue
            if ap is False:
                errors.append(_err(_join(path, str(name)), f"不允许的额外字段 {name!r}"))
            elif isinstance(ap, dict):
                errors.extend(validate_instance(sub_value, ap, path=_join(path, str(name)), depth=depth + 1))
        if "minProperties" in schema and len(value) < schema["minProperties"]:
            errors.append(_err(path, f"对象字段数不能少于 {schema['minProperties']}"))
        if "maxProperties" in schema and len(value) > schema["maxProperties"]:
            errors.append(_err(path, f"对象字段数不能多于 {schema['maxProperties']}"))

    if isinstance(value, list):
        if "minItems" in schema and len(value) < schema["minItems"]:
            errors.append(_err(path, f"数组元素不能少于 {schema['minItems']}"))
        if "maxItems" in schema and len(value) > schema["maxItems"]:
            errors.append(_err(path, f"数组元素不能多于 {schema['maxItems']}"))
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for i, item in enumerate(value):
                errors.extend(validate_instance(item, item_schema, path=f"{path}[{i}]", depth=depth + 1))

    if "anyOf" in schema:
        if not any(not validate_instance(value, sub, path=path, depth=depth + 1) for sub in schema["anyOf"]):
            errors.append(_err(path, "不满足 anyOf 中任何一个 schema"))
    if "oneOf" in schema:
        matched = sum(1 for sub in schema["oneOf"] if not validate_instance(value, sub, path=path, depth=depth + 1))
        if matched != 1:
            errors.append(_err(path, f"oneOf 要求恰好匹配一个 schema（实际 {matched} 个）"))
    if "allOf" in schema:
        for sub in schema["allOf"]:
            errors.extend(validate_instance(value, sub, path=path, depth=depth + 1))
    if "not" in schema:
        if not validate_instance(value, schema["not"], path=path, depth=depth + 1):
            errors.append(_err(path, "不应满足 not 指定的 schema"))

    return errors


def _check_scalars(value: Any, schema: dict[str, Any], path: str, errors: list[dict[str, str]]) -> None:
    if "enum" in schema and isinstance(schema["enum"], list):
        if not any(json_equal(value, candidate) for candidate in schema["enum"]):
            errors.append(_err(path, f"值必须属于 enum：{json.dumps(schema['enum'], ensure_ascii=False)}"))
    if "const" in schema and not json_equal(value, schema["const"]):
        errors.append(_err(path, f"值必须等于 const：{json.dumps(schema['const'], ensure_ascii=False)}"))

    if isinstance(value, str):
        if "minLength" in schema and len(value) < schema["minLength"]:
            errors.append(_err(path, f"字符串长度不能少于 {schema['minLength']}"))
        if "maxLength" in schema and len(value) > schema["maxLength"]:
            errors.append(_err(path, f"字符串长度不能多于 {schema['maxLength']}"))
        if "pattern" in schema:
            try:
                if not re.search(schema["pattern"], value):
                    errors.append(_err(path, f"字符串不匹配 pattern: {schema['pattern']}"))
            except re.error:
                errors.append(_err(path, "schema 中的 pattern 不是合法正则"))

    if _is_number(value):
        if "minimum" in schema and value < schema["minimum"]:
            errors.append(_err(path, f"数值不能小于 {schema['minimum']}"))
        if "maximum" in schema and value > schema["maximum"]:
            errors.append(_err(path, f"数值不能大于 {schema['maximum']}"))
        if "exclusiveMinimum" in schema and value <= schema["exclusiveMinimum"]:
            errors.append(_err(path, f"数值必须大于 {schema['exclusiveMinimum']}"))
        if "exclusiveMaximum" in schema and value >= schema["exclusiveMaximum"]:
            errors.append(_err(path, f"数值必须小于 {schema['exclusiveMaximum']}"))


def is_valid(value: Any, schema: Any, *, path: str = "$") -> bool:
    return not validate_instance(value, schema, path=path)
