"""本地命令路径检查，解析流程来自 DeerFlow sandbox/tools.py。

先验证模型给出的虚拟路径，再由 LocalSandbox 映射到真实路径。
保留生产的 shlex 分词、URL 排除、cd/变量路径/../根路径检查。
此模块只是开启 host bash 后的尽力防护，无法分析任意程序的真实文件访问。
Teacher 不开放尚未实现的 Skills、ACP、MCP 和自定义挂载。
"""

import re
import shlex
import os

VIRTUAL_PATH_PREFIX = "/mnt/user-data"

_ABSOLUTE_PATH_PATTERN = re.compile(r"(?<![:\w])(?<!:/)/(?:[^\s\"'`;&|<>()]+)")

_SHELL_VARIABLE_PATH_PATTERN = re.compile(
    r"\$([A-Za-z_][A-Za-z0-9_]*|[0-9])/(?=([^\s\"'`;&|<>()]*))"
)

_NAMED_TILDE_PATH_PATTERN = re.compile(
    r"(?<![^\s=:;&|<>()\"'`])~[A-Za-z0-9._-]+/[^\s\"'`;&|<>()]*"
)

_PWD_REBIND_PATTERN = re.compile(r"(?<!\$)\bPWD\b")

_CDPATH_PATTERN = re.compile(r"\bCDPATH\b")

_IDENTIFIER_BRACE_BLOCK_PATTERN = re.compile(r"\{([^{}]*)\}")

_IDENTIFIER_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")

_FILE_URL_PATTERN = re.compile(r"\bfile://\S+", re.IGNORECASE)

_URL_WITH_SCHEME_PATTERN = re.compile(r"^[a-z][a-z0-9+.-]*://", re.IGNORECASE)

_URL_IN_COMMAND_PATTERN = re.compile(
    r"\b[a-z][a-z0-9+.-]*://[^\s\"'`;&|<>()]+", re.IGNORECASE
)

_DOTDOT_PATH_SEGMENT_PATTERN = re.compile(r"(?:^|[/\\=])\.\.(?:$|[/\\])")

_LOCAL_BASH_PATH_RECOVERY_GUIDANCE = "For environment questions, use command-only probes such as uname; otherwise use an allowed virtual path. Do not repeat the rejected path."

_LOCAL_BASH_SYSTEM_PATH_PREFIXES = (
    "/bin/",
    "/usr/bin/",
    "/usr/sbin/",
    "/sbin/",
    "/opt/homebrew/bin/",
    "/dev/",
)


_LOCAL_BASH_CWD_COMMANDS = {"cd", "pushd"}

# Teacher 在 Windows 运行 PowerShell，补充其目录切换别名；其余路径解析
# 仍参照生产 POSIX 流程，不宣称完整理解 PowerShell 语法。
if os.name == "nt":
    _LOCAL_BASH_CWD_COMMANDS |= {"set-location", "sl", "chdir", "push-location"}

_LOCAL_BASH_COMMAND_WRAPPERS = {"command", "builtin"}

_LOCAL_BASH_COMMAND_PREFIX_KEYWORDS = {
    "!",
    "{",
    "case",
    "do",
    "elif",
    "else",
    "for",
    "if",
    "select",
    "then",
    "time",
    "until",
    "while",
}

_LOCAL_BASH_COMMAND_END_KEYWORDS = {"}", "done", "esac", "fi"}

_LOCAL_BASH_ROOT_PATH_COMMANDS = {
    "awk",
    "cat",
    "cp",
    "du",
    "find",
    "grep",
    "head",
    "less",
    "ln",
    "ls",
    "more",
    "mv",
    "rm",
    "sed",
    "tail",
    "tar",
}

_SHELL_COMMAND_SEPARATORS = {";", "&&", "||", "|", "|&", "&", "(", ")"}

_SHELL_REDIRECTION_OPERATORS = {
    "<",
    ">",
    "<<",
    ">>",
    "<<<",
    "<>",
    ">&",
    "<&",
    "&>",
    "&>>",
    ">|",
}


def _is_non_file_url_token(token: str) -> bool:
    """识别网络 URL，包括 --url=https://...，避免把网址中的 / 当成本机路径。"""
    values = [token]
    if "=" in token:
        values.append(token.split("=", 1)[1])

    for value in values:
        match = _URL_WITH_SCHEME_PATTERN.match(value)
        if match and not value.lower().startswith("file://"):
            return True
    return False


def _non_file_url_spans(command: str) -> list[tuple[int, int]]:
    spans = []
    for match in _URL_IN_COMMAND_PATTERN.finditer(command):
        if not match.group().lower().startswith("file://"):
            spans.append(match.span())
    return spans


def _is_in_spans(position: int, spans: list[tuple[int, int]]) -> bool:
    return any(start <= position < end for start, end in spans)


def _has_dotdot_path_segment(token: str) -> bool:
    if _is_non_file_url_token(token):
        return False
    return bool(_DOTDOT_PATH_SEGMENT_PATTERN.search(token))


def _split_shell_tokens(command: str) -> list[str]:
    try:
        normalized = (
            command.replace("\r\n", "\n").replace("\r", "\n").replace("\n", " ; ")
        )
        lexer = shlex.shlex(normalized, posix=True, punctuation_chars=True)
        lexer.whitespace_split = True
        lexer.commenters = ""
        return list(lexer)
    except ValueError:
        # The shell will reject malformed quoting later; keep validation
        # best-effort instead of turning syntax errors into security messages.
        return command.split()


_SHELL_PATH_HARD_TERMINATORS = frozenset("\"'`;&|<>()")


def _absolute_path_token_occurrences(
    command: str, tokens: list[str]
) -> list[tuple[int, int, str]]:
    """保留路径单词在原命令中的位置；引号中的空格属于同一个路径。
    不能让后面的合法路径错误地替前面的非法路径提供豁免。"""
    occurrences: list[tuple[int, int, str]] = []
    for token in tokens:
        if "/" not in token:
            continue
        start = command.find(token)
        while start != -1:
            occurrences.append((start, start + len(token), token))
            start = command.find(token, start + 1)
    return occurrences


def _extend_absolute_path_within_span(
    command: str, match_start: int, span_end: int
) -> str:
    """在同一个单词范围内补全含空格路径，到引号或控制字符处停止。"""
    chars: list[str] = []
    for char in command[match_start:span_end]:
        if char in _SHELL_PATH_HARD_TERMINATORS:
            break
        chars.append(char)
    return "".join(chars)


def _shell_absolute_path_candidate(
    command: str, occurrences: list[tuple[int, int, str]], match: re.Match[str]
) -> str | None:
    """结合原始扫描与 shlex 单词，取得完整候选路径，而不是只验证空格前的部分。"""
    covering = [item for item in occurrences if item[0] <= match.start() < item[1]]
    if not covering:
        return match.group()
    start, end, token = max(covering, key=lambda item: item[1] - item[0])
    if token.startswith("/") and start == match.start():
        return token
    if token.startswith("/") and start < match.start():
        return None
    extended = _extend_absolute_path_within_span(command, match.start(), end)
    return extended or match.group()


def _is_shell_command_separator(token: str) -> bool:
    return token in _SHELL_COMMAND_SEPARATORS


def _is_shell_redirection_operator(token: str) -> bool:
    return token in _SHELL_REDIRECTION_OPERATORS


def _is_shell_assignment(token: str) -> bool:
    name, separator, _ = token.partition("=")
    if not separator or not name:
        return False
    return bool(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name))


def _reject_path_traversal(path):
    # 使用分段检查而不是字符串前缀，/workspace/../outputs 也不允许。
    if ".." in path.replace("\\", "/").split("/"):
        raise PermissionError("路径不允许包含 ..")


def _is_allowed_local_bash_absolute_path(
    path, allowed_paths, *, allow_system_paths, thread_data
):
    _reject_path_traversal(path)
    for category in ("workspace", "uploads", "outputs"):
        root = f"/mnt/user-data/{category}"
        if path == root or path.startswith(root + "/"):
            # 调用 LocalSandbox 的路径解析器，复用真实路径、链接和固定根检查。
            thread_data["_resolve"](path)
            return True
    return allow_system_paths and any(
        path == prefix.rstrip("/") or path.startswith(prefix)
        for prefix in _LOCAL_BASH_SYSTEM_PATH_PREFIXES
    )


def _next_cd_target(tokens: list[str], start_index: int) -> tuple[str | None, int]:
    index = start_index
    while index < len(tokens):
        token = tokens[index]
        if _is_shell_command_separator(token):
            return None, index
        if _is_shell_redirection_operator(token):
            index += 2
            continue
        if token == "--":
            index += 1
            continue
        if token in {"-L", "-P", "-e", "-@"}:
            index += 1
            continue
        if token.startswith("-") and token != "-":
            index += 1
            continue
        return token, index + 1
    return None, index


def _validate_local_bash_cwd_target(
    command_name: str,
    target: str | None,
    allowed_paths: list[str],
    thread_data: dict | None,
) -> None:
    if target is None or target == "-":
        raise PermissionError(
            f"Unsafe working directory change in command: {command_name}. Use paths under {VIRTUAL_PATH_PREFIX}"
        )
    if target.startswith(("$", "`")):
        raise PermissionError(
            f"Unsafe working directory change in command: {command_name} {target}. Use paths under {VIRTUAL_PATH_PREFIX}"
        )
    if target.startswith("~"):
        raise PermissionError(
            f"Unsafe working directory change in command: {command_name} {target}. Use paths under {VIRTUAL_PATH_PREFIX}"
        )
    if target.startswith("/"):
        _reject_path_traversal(target)
        if not _is_allowed_local_bash_absolute_path(
            target, allowed_paths, allow_system_paths=False, thread_data=thread_data
        ):
            raise PermissionError(
                f"Unsafe working directory change in command: {command_name} {target}. Use paths under {VIRTUAL_PATH_PREFIX}"
            )


def _validate_local_bash_root_path_args(
    command_name: str, tokens: list[str], start_index: int
) -> None:
    if command_name not in _LOCAL_BASH_ROOT_PATH_COMMANDS:
        return

    index = start_index
    while index < len(tokens):
        token = tokens[index]
        if _is_shell_command_separator(token):
            return
        if _is_shell_redirection_operator(token):
            index += 2
            continue
        if token == "/" and not _is_non_file_url_token(token):
            raise PermissionError(
                f"Unsafe absolute paths in command: /. Use paths under {VIRTUAL_PATH_PREFIX}"
            )
        index += 1


def _validate_local_bash_shell_tokens(
    command: str, allowed_paths: list[str], tokens: list[str], thread_data: dict | None
) -> None:
    """补充绝对路径正则看不到的越界：../、CDPATH、cd、pushd 和裸根目录参数。"""
    if re.search(r"\$\([^)]*\b(?:cd|pushd)\b", command):
        raise PermissionError(
            f"Unsafe working directory change in command substitution. Use paths under {VIRTUAL_PATH_PREFIX}"
        )
    if _CDPATH_PATTERN.search(command):
        raise PermissionError(
            f"Unsafe working directory change via CDPATH. Use paths under {VIRTUAL_PATH_PREFIX}"
        )

    for token in tokens:
        if _is_shell_command_separator(token) or _is_shell_redirection_operator(token):
            continue
        if _has_dotdot_path_segment(token):
            raise PermissionError("Access denied: path traversal detected")

    at_command_start = True
    index = 0
    while index < len(tokens):
        token = tokens[index]

        if _is_shell_command_separator(token):
            at_command_start = True
            index += 1
            continue

        if _is_shell_redirection_operator(token):
            index += 1
            continue

        if at_command_start and _is_shell_assignment(token):
            index += 1
            continue

        command_name = token.rsplit("/", 1)[-1]
        if os.name == "nt":
            command_name = command_name.lower()
        if (
            at_command_start
            and command_name
            in _LOCAL_BASH_COMMAND_PREFIX_KEYWORDS | _LOCAL_BASH_COMMAND_END_KEYWORDS
        ):
            index += 1
            continue

        if not at_command_start:
            index += 1
            continue

        at_command_start = False
        if command_name in _LOCAL_BASH_COMMAND_WRAPPERS and index + 1 < len(tokens):
            wrapped_name = tokens[index + 1].rsplit("/", 1)[-1]
            if wrapped_name in _LOCAL_BASH_CWD_COMMANDS:
                target, next_index = _next_cd_target(tokens, index + 2)
                _validate_local_bash_cwd_target(
                    wrapped_name, target, allowed_paths, thread_data
                )
                index = next_index
                continue
            _validate_local_bash_root_path_args(wrapped_name, tokens, index + 2)

        if command_name not in _LOCAL_BASH_CWD_COMMANDS:
            _validate_local_bash_root_path_args(command_name, tokens, index + 1)
            index += 1
            continue

        target, next_index = _next_cd_target(tokens, index + 1)
        _validate_local_bash_cwd_target(
            command_name, target, allowed_paths, thread_data
        )
        index = next_index


def _braces_are_identifier_placeholders_only(fragment: str) -> bool:
    """只豁免 {id} 一类文本占位符；{etc,var} 和 ${HOME} 仍是可展开的真实路径。"""
    if "${" in fragment:
        return False
    blocks = _IDENTIFIER_BRACE_BLOCK_PATTERN.findall(fragment)
    # Every brace must be part of a balanced ``{...}`` block (no stray/nested braces).
    if fragment.count("{") != len(blocks) or fragment.count("}") != len(blocks):
        return False
    return all(_IDENTIFIER_PATTERN.fullmatch(inner) for inner in blocks)


def _is_non_path_literal_fragment(fragment: str) -> bool:
    """与生产一致，中文片段和单标识符模板按文本处理，减少提示词/URL 误报。
    这也是尽力检查的边界：不能据此宣称能分析任意代码或保证文件访问隔离。"""
    if any(ord(ch) > 127 for ch in fragment):
        return True
    if "{" in fragment or "}" in fragment:
        return _braces_are_identifier_placeholders_only(fragment)
    return False


def validate_local_bash_command_paths(command: str, thread_data: dict | None) -> None:
    """命令执行前的静态路径检查；开启 host bash 后仍只能用于可信任务。
    先检查 Windows 表达式和 file://，再按完整 shell 单词检查绝对路径、
    工作目录切换、变量前缀与主目录展开。$PWD/ 可按相对路径处理，
    但命令重绑定 PWD 后不再豁免。系统可执行文件/设备前缀保留生产白名单。
    Teacher 只开放三类 user-data 目录，具体解析由绑定的 LocalSandbox 校验。
    此检查不能限制 Python open()、编码载荷或动态拼接的宿主机访问。"""
    if thread_data is None:
        raise RuntimeError("Thread data not available for local sandbox")

    # Windows 使用 PowerShell，补充拒绝盘符、UNC、环境变量和主目录表达式。
    # 这些表达式不属于生产 POSIX shlex 的解析范围；不能假称覆盖整个 PS 语法。
    if re.search(r"(?i)(?:[a-z]:[\\/]|\\\\|\$env:|\$\{env:|~[/\\])", command):
        raise PermissionError(
            "不允许宿主机盘符、UNC、环境变量或主目录路径；请使用工作目录相对路径"
        )
    # PowerShell 的 \Windows 指向当前驱动器根，而非 workspace。
    if os.name == "nt" and re.search(r"(?:^|[\s\"'=])\\", command):
        raise PermissionError("不允许从当前驱动器根开始的路径")

    # Block file:// URLs which bypass the absolute-path regex but allow local file exfiltration
    file_url_match = _FILE_URL_PATTERN.search(command)
    if file_url_match:
        raise PermissionError(
            f"Unsafe file:// URL in command: {file_url_match.group()}. Use paths under {VIRTUAL_PATH_PREFIX}. {_LOCAL_BASH_PATH_RECOVERY_GUIDANCE}"
        )

    unsafe_paths: list[str] = []
    allowed_paths = []  # Teacher 尚未纳入 MCP/Skills/ACP/自定义挂载。
    tokens = _split_shell_tokens(command)
    _validate_local_bash_shell_tokens(command, allowed_paths, tokens, thread_data)
    path_token_occurrences = _absolute_path_token_occurrences(command, tokens)
    url_spans = _non_file_url_spans(command)

    for match in _ABSOLUTE_PATH_PATTERN.finditer(command):
        if _is_in_spans(match.start(), url_spans):
            continue
        absolute_path = match.group()
        if _is_non_path_literal_fragment(absolute_path):
            continue
        candidate = _shell_absolute_path_candidate(
            command, path_token_occurrences, match
        )
        if candidate is None:
            continue
        if _is_allowed_local_bash_absolute_path(
            candidate, allowed_paths, allow_system_paths=True, thread_data=thread_data
        ):
            continue

        unsafe_paths.append(candidate)

    # A variable's value is unknown here, so its path is never allowed. The one
    # exception is ``$PWD``: ``$PWD/.venv/bin`` names the same file as the
    # relative ``.venv/bin``, which this guard already accepts, unless the
    # command rebinds ``PWD`` itself.
    # The prose exemption used above does not apply: ``$HOME/文档`` is a real
    # host directory.
    pwd_is_workspace = not _PWD_REBIND_PATTERN.search(command)
    for match in _SHELL_VARIABLE_PATH_PATTERN.finditer(command):
        if _is_in_spans(match.start(), url_spans):
            continue
        name, remainder = match.group(1), match.group(2)
        if name == "PWD" and pwd_is_workspace:
            continue
        # ``$1/1024`` and ``$1/$2`` are awk-style field arithmetic
        # (``awk '{print $1/$2}'``), not paths: standard top-level host
        # directories do not start with a digit.
        if name.isdigit() and remainder.removeprefix("$")[:1].isdigit():
            continue
        unsafe_paths.append(match.group() + remainder)

    for match in _NAMED_TILDE_PATH_PATTERN.finditer(command):
        if _is_in_spans(match.start(), url_spans):
            continue
        unsafe_paths.append(match.group())

    if unsafe_paths:
        unsafe = ", ".join(sorted(dict.fromkeys(unsafe_paths)))
        raise PermissionError(
            f"Unsafe absolute paths in command: {unsafe}. Use paths under {VIRTUAL_PATH_PREFIX}. {_LOCAL_BASH_PATH_RECOVERY_GUIDANCE}"
        )


def prepare_local_command(command, resolve):
    """共享同步/异步执行前检查；resolve 是绑定实例的真实路径校验器。"""
    if (
        not isinstance(command, str)
        or not command.strip()
        or len(command) > 10000
        or "\x00" in command
    ):
        raise ValueError("命令必须非空、无 NUL，且不超过 10000 字符")
    validate_local_bash_command_paths(command, {"_resolve": resolve})
    # 相对文件也走固定根校验，拦截指向目录外的现有符号链接。
    # 这不能防止命令内部计算路径或检查之后再改链接，仍不构成 OS 隔离。
    for token in _split_shell_tokens(command):
        if (
            token
            and not token.startswith(("-", "$", "/"))
            and not _is_non_file_url_token(token)
        ):
            if re.fullmatch(r"[\w. /\\-]+", token):
                resolve("/mnt/user-data/workspace/" + token.replace("\\", "/"))
    # 对明确的虚拟路径做平台无关映射；只替换已完整校验的同一 shell 单词。
    # 单引号、双引号包围的路径整体捕获，含空格路径也不能被截成多条参数。
    pattern = re.compile(
        r"""(?P<quote>['"])(?P<quoted>/mnt/user-data/[^'"]*)(?P=quote)|(?P<bare>/mnt/user-data/[^\s"';&|<>()`]+)"""
    )

    def replace(match):
        path = match.group("quoted") or match.group("bare")
        host = str(resolve(path))
        # PS 单引号以两个单引号转义；POSIX 使用标准 shlex.quote。
        return (
            "'" + host.replace("'", "''") + "'"
            if os.name == "nt"
            else shlex.quote(host)
        )

    return pattern.sub(replace, command)
