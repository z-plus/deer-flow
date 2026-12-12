"""技能工具声明：参照生产 skills/parser.py 和 skills/tool_policy.py。

声明只按工具名匹配，不解释命令参数；Bash(git status) 不等于 bash 权限。
"""

ALIASES = {
    "Bash": "bash",
    "Edit": "str_replace",
    "Glob": "glob",
    "Grep": "grep",
    "Read": "read_file",
    "WebFetch": "web_fetch",
    "WebSearch": "web_search",
    "Write": "write_file",
}
# Teacher 当前只注册了 read_file。其他生产内置名称不在这里虚构工具。
ALWAYS_AVAILABLE = frozenset({"read_file"})


def parse_allowed_tools(raw):
    """None 表示未声明；[] 表示显式空声明。标量支持生产便携别名。

    YAML 列表中的名字保持原样，与生产一致；不是所有格式都做别名转换。
    标量按括号外空白分词，保留带引号的参数模式，不将其误拆成新权限。
    """
    if raw is None:
        return None
    scalar = isinstance(raw, str)
    if scalar:
        tokens, current = [], []
        depth, quote, escaped = 0, None, False
        for char in raw:
            if escaped:
                current.append(char)
                escaped = False
                continue
            if char == "\\":
                current.append(char)
                escaped = True
                continue
            if quote is not None:
                current.append(char)
                if char == quote:
                    quote = None
                continue
            if char in {"'", '"'}:
                quote = char
                current.append(char)
                continue
            if char.isspace() and depth == 0:
                if current:
                    tokens.append("".join(current))
                    current = []
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                if depth == 0:
                    raise ValueError("allowed-tools 括号不匹配")
                depth -= 1
            current.append(char)
        if quote is not None or depth:
            raise ValueError("allowed-tools 引号或括号未闭合")
        if current:
            tokens.append("".join(current))
        raw = tokens
    if not isinstance(raw, list) or any(
        not isinstance(v, str) or not v.strip() for v in raw
    ):
        raise ValueError("allowed-tools 必须是字符串或非空工具名组成的列表")
    return tuple(
        ALIASES.get(v.strip(), v.strip())
        if scalar and "(" not in v and ")" not in v
        else v.strip()
        for v in raw
    )


def allowed_names(skills):
    """显式声明取并集；没有任何显式声明时才返回 None（不额外限制）。"""
    declarations = [s.allowed_tools for s in skills if s.allowed_tools is not None]
    if not declarations:
        return None
    return set().union(*declarations, ALWAYS_AVAILABLE)
