"""把坏掉的 JSON 修回来：先试零成本的本地规则，再让大模型动手。

本地能修的都是「一眼可判」的写法问题（注释、尾逗号、裸键、Python 字面量），
修完还要能 json.loads 才算数；改不动才把原文和解析器的报错一起发给大模型。
接口地址 / 模型 / API Key 复用「配置 → 大模型」那份，和文字识别、翻译共用。
"""
import json
import re

from toolbox_app.kit import llmkit, translatekit


class JsonFixError(Exception):
    """配置缺失、接口报错、模型两次都给出非法 JSON 等可读错误。"""


# 单次最多塞这么多字给模型，再长就该先分块
MAX_INPUT = 24000

_COMMENT_RE = re.compile(r"/\*.*?\*/|(?<!:)//[^\n]*", re.S)
_TRAILING_COMMA_RE = re.compile(r",(\s*[}\]])")
_UNQUOTED_KEY_RE = re.compile(r'([{,]\s*)([A-Za-z_$][\w$.-]*)(\s*:)')
_PY_LITERAL_RE = re.compile(r'(?<![\w"\'])(True|False|None)(?![\w"\'])')
_PY_LITERAL_MAP = {"True": "true", "False": "false", "None": "null"}

FIX_SYSTEM = (
    "你是 JSON 修复器。用户给的文本本该是 JSON，但语法坏了、或者被截断了。"
    "只输出修好的完整 JSON：不要解释、不要 Markdown 代码块、不要注释、不要尾逗号。"
    "字段名和数值不要改，中文字符串保持原样（不要转成 \\u 转义）；"
    "如果结构被截断，按已有的括号层级补最少的字符把它闭合；"
    "实在无法确定时，宁可删掉残缺的最后一项，也不要编造新字段。"
)


def try_local_fix(text):
    """不花钱的修法：去注释、去尾逗号、给裸键补引号、Python 字面量转 JSON。

    能修好就返回缩进后的文本，修不好返回 None（改坏了 json.loads 会直接失败，
    所以不会退给用户一份「看起来对但其实错」的结果）。
    """
    fixed = (text or "").strip()
    if not fixed:
        return None
    fixed = fixed.lstrip("\ufeff").replace("\u200b", "")
    fixed = _COMMENT_RE.sub("", fixed)
    fixed = _TRAILING_COMMA_RE.sub(r"\1", fixed)
    fixed = _UNQUOTED_KEY_RE.sub(
        lambda m: '%s"%s"%s' % (m.group(1), m.group(2), m.group(3)), fixed)
    fixed = _PY_LITERAL_RE.sub(lambda m: _PY_LITERAL_MAP[m.group(1)], fixed)
    try:
        parsed = json.loads(fixed)
    except ValueError:
        return None
    return json.dumps(parsed, indent=2, ensure_ascii=False)


def _strip_fence(text):
    """模型偶尔还是会把 JSON 包在 ```json 里，拆掉再解析。"""
    body = (text or "").strip()
    if body.startswith("```"):
        body = re.sub(r"^```[a-zA-Z]*\s*", "", body)
        body = re.sub(r"\s*```$", "", body)
    return body.strip()


def repair_with_llm(text, error="", settings=None, timeout=None):
    """让大模型修一次；它给的东西解不动就带着这次的报错再问一次。"""
    settings = settings or llmkit.load_settings()
    if not llmkit.ready(settings):
        raise JsonFixError("还没配大模型接口：主界面「配置」→「大模型」里填接口地址、模型和 API Key")
    body = (text or "").strip()
    if not body:
        raise JsonFixError("没有可修复的内容")
    if len(body) > MAX_INPUT:
        raise JsonFixError("内容太长（%d 字符，上限 %d），先删掉明显坏掉的部分或分块处理"
                           % (len(body), MAX_INPUT))
    user = "解析器报错：%s\n\n原文：\n%s" % ((error or "语法错误").strip(), body)
    fixed = _strip_fence(translatekit.ask_llm(FIX_SYSTEM, user, settings, timeout))
    try:
        parsed = json.loads(fixed)
    except ValueError as first:
        retry = ("上一次的修改仍然解析失败：%s\n请重新输出完整、合法的 JSON。\n\n原文：\n%s"
                 % (first, body))
        fixed = _strip_fence(translatekit.ask_llm(FIX_SYSTEM, retry, settings, timeout))
        try:
            parsed = json.loads(fixed)
        except ValueError as second:
            raise JsonFixError("模型两次都没给出合法 JSON（%s）" % second)
    return json.dumps(parsed, indent=2, ensure_ascii=False)


def repair(text, error="", settings=None, timeout=None):
    """返回 (修好的文本, 来源)，来源是 "local" 或 "llm"。"""
    local = try_local_fix(text)
    if local is not None:
        return local, "local"
    return repair_with_llm(text, error, settings, timeout), "llm"
