import logging
from dataclasses import dataclass
from typing import Callable

from thefuzz import process

from src.core.bot.message import MessageType
from src.core.bot.perm import PermissionLevel

@dataclass(frozen=True)
class CommandScope:
    """
    指令的对话场景限制。

    :param types: 允许的对话场景，单个 MessageType 或 MessageType 列表。
                  GUILD=频道公屏，DIRECT=频道私信，GROUP=群聊，C2C=私聊
    :param denied_reply: 场景失配时的回复内容，可自定义
    """
    types: MessageType | list[MessageType]
    denied_reply: str = "该指令不可在当前对话场景下使用"

    def __post_init__(self):
        if isinstance(self.types, MessageType):
            object.__setattr__(self, "types", frozenset([self.types]))
        else:
            object.__setattr__(self, "types", frozenset(self.types))


__commands_primary__: dict[str, dict[str, str]] = {}
__commands__: dict[str, dict[str, tuple[Callable, PermissionLevel, bool, bool,
                                          CommandScope | None]]] = {}
__modules__: dict[str, str | Callable[[], str]] = {}


@dataclass(frozen=True)
class ScheduledJobInfo:
    """定时任务的元数据"""
    func: Callable
    cron: str                                 # 标准 5 段cron表达式，如 "0 9 * * *"
    module_name: str = ""
    message_type: MessageType | None = None   # None = 纯定时任务，不传递 message
    target: str | None = None                 # 消息目标 ID，纯定时任务时为 None
    block_message_queue: bool = False         # 是否在执行时阻塞对应模块消息（对多线程消息无效）


__scheduled_jobs__: dict[str, list[ScheduledJobInfo]] = {}


@dataclass(frozen=True)
class HookInfo:
    """
    消息钩子的注册信息。

    钩子在消息被筛选（@ / 指令判定）与指令分发前触发，可以看到全量消息，
    并可通过 consume 拦截后续处理。

    :param func: 钩子的处理函数，签名为 func(message: RobotMessage)
    :param tokens: 命中的消息首 token，'*' 代表匹配任意消息，'前缀*' 代表前缀匹配
    :param permission_level: 允许触发该钩子的权限等级
    :param scope: 限制钩子可用的对话场景，为 CommandScope，不指定时无限制
    :param consume: 命中后是否终止后续筛选与指令分发
    """
    func: Callable
    tokens: tuple[str, ...]
    permission_level: PermissionLevel = PermissionLevel.USER
    scope: CommandScope | None = None
    consume: bool = False

    def match_token(self, first_token: str) -> bool:
        """判断消息首 token 是否命中该钩子"""
        return any(token == '*' or token == first_token or
                   (token.endswith('*') and first_token.startswith(token[:-1]))
                   for token in self.tokens)


# 以「模块名.函数名」为唯一标识，按注册顺序匹配
__hooks__: dict[str, HookInfo] = {}


def hook(tokens: list, permission_level: PermissionLevel = PermissionLevel.USER,
         scope: CommandScope | None = None, consume: bool = False):
    """
        注册一个消息钩子，在消息被筛选前按注册顺序依次匹配。

        :param tokens: 命中的消息首 token，'*' 代表匹配任意消息，'前缀*' 代表前缀匹配
        :param permission_level: 允许触发该钩子的权限等级，默认为USER，代表用户都可触发
        :param scope: 限制钩子可用的对话场景，为 CommandScope，不指定时无限制
        :param consume: 命中后是否终止后续筛选与指令分发，默认为否
    """

    def decorator(func):
        if not tokens:
            raise ValueError(f'Function {func.__name__} requires tokens')

        hook_id = f"{func.__module__ or 'default.unknown'}.{func.__name__}"
        if hook_id in __hooks__:
            raise ValueError(f'Hook {hook_id} has been registered')

        __hooks__[hook_id] = HookInfo(
            func=func,
            tokens=tuple(str(token).lower() for token in tokens),
            permission_level=permission_level,
            scope=scope,
            consume=consume)
        return func

    return decorator


def command(tokens: list, permission_level: PermissionLevel = PermissionLevel.USER,
            is_command: bool = True, multi_thread: bool = False,
            scope: CommandScope | None = None):
    """
        创建一条命令。

        :param tokens: 指令的调用名
        :param permission_level: 执行需要的权限等级，默认为USER，代表用户都可执行，MOD为内容审核用户，ADMIN为管理员
        :param is_command: 代表该条指令需不需要前置 "/"
        :param multi_thread: 同一文件下注册的函数是否只有一个工作线程，若为多线程则同文件同上下文（如同一群组）只有一个工作线程
        :param scope: 限制该指令可用的对话场景，为 CommandScope，不指定时无限制。
                      失配时将以 CommandScope.denied_reply 回复

        multi_thread为真时，线程生命周期最多一小时
    """

    def decorator(func):
        if not tokens:
            raise ValueError(f'Function {func.__name__} requires tokens')

        module_name = func.__module__ or "default.unknown"  # 根据函数注册的位置分类处理

        __commands__.setdefault(module_name, {})
        __commands_primary__.setdefault(module_name, {})
        primary_token_name = (f'/{tokens[0]}' if is_command else f'{tokens[0]}').lower()
        __commands_primary__[module_name][primary_token_name] = func.__name__  # 记录第一个 token 对应的方法

        for token in tokens:
            token_name = (f'/{token}' if is_command else f'{token}').lower()  # 忽略大小写直接匹配
            __commands__[module_name][token_name] = (
                func, permission_level, is_command, multi_thread, scope)
        return func

    return decorator


def module(name: str,
           version: str | Callable[[], str]):
    """
        注册一个模块。

        :param name: 模块名
        :param version: 模块版本号，可以为返回版本号的函数
    """

    def decorator(func):
        __modules__[name] = version
        return func

    logging.getLogger("entry").debug(
        '[obot-init] 载入模块 %s %s',
        name,
        version if isinstance(version, str) else "v_dynamic"
    )

    return decorator


def parse_uuid(uuid: str) -> tuple[MessageType, str]:
    """从 uuid 解析消息类型和目标 ID，uuid 格式为 {prefix}_{id}"""
    uuid_prefix_map = {
        "guild_": MessageType.GUILD,
        "direct_": MessageType.DIRECT,
        "group_": MessageType.GROUP,
        "c2c_": MessageType.C2C,
    }
    for prefix, msg_type in uuid_prefix_map.items():
        if uuid.startswith(prefix) and len(uuid) > len(prefix):
            return msg_type, uuid[len(prefix):]
    raise ValueError(f"Invalid uuid: {uuid!r}, "
                     f"must start with guild_/direct_/group_/c2c_ "
                     f"and non-empty id")


def scheduled(cron: str, targets: list[str], no_target: bool = False, block_message_queue: bool = False):
    """
        注册一条定时主动消息任务。

        :param cron: 标准 5 段 cron 表达式，如 "0 9 * * *" (分 时 日 月 周)
        :param targets: 目标 uuid 列表，格式为 {prefix}_{id}
                        可通过 /chat_scene_id 获取：
                        guild_{channel_id}   -> 频道消息
                        direct_{guild_id}    -> 频道私信
                        group_{group_openid} -> 群聊消息
                        c2c_{openid}         -> 私聊消息
        :param no_target: 可选，为 True 时设定为纯定时任务，方法将不传递 message 参数
        :param block_message_queue: 可选，为 True 时会在执行时阻塞对应模块消息（对多线程消息无效）
    """

    def decorator(func):
        module_name = func.__module__ or "default.unknown"

        __scheduled_jobs__.setdefault(module_name, [])
        if no_target:
            # 纯定时任务，不传递 message 参数
            __scheduled_jobs__[module_name].append(
                ScheduledJobInfo(func=func, cron=cron, module_name=module_name,
                                 block_message_queue=block_message_queue))
        else:
            for uuid in targets:
                message_type, target_id = parse_uuid(uuid)
                __scheduled_jobs__[module_name].append(
                    ScheduledJobInfo(func=func, cron=cron,
                                     message_type=message_type, target=target_id,
                                     module_name=module_name,
                                     block_message_queue=block_message_queue))
        return func

    return decorator


def get_command_count() -> int:
    """获取当前注册的主指令数量 (不包括别名)"""
    return sum(len(module_commands) for module_commands in __commands_primary__.values())


def find_similar_commands(input_cmd: str, limit: int = 3,
                          permission_level: PermissionLevel = PermissionLevel.USER) -> list[str]:
    """
    在已注册的指令中模糊查找与输入最相似的候选指令。

        :param input_cmd: 用户输入的指令，如 "/cf"
        :param limit: 返回候选的最大数量
        :param permission_level: 用户的权限等级，不会返回权限不足的指令
        :return: 候选指令名列表，按相似度降序
    """
    if not input_cmd:
        return []

    command_levels: dict[str, PermissionLevel] = {}
    for module_commands in __commands__.values():
        for cmd, (_, execute_level, _, _, _) in module_commands.items():
            if not cmd.startswith('/'):
                continue
            name = cmd[:-1] if cmd.endswith('*') else cmd
            if name not in command_levels:
                command_levels[name] = execute_level

    accessible_commands = [name for name, level in command_levels.items()
                           if level <= permission_level]
    candidates = process.extract(input_cmd, accessible_commands, limit=limit)

    suggestions: list[str] = []
    for candidate, ratio in candidates:
        if ratio >= 50 and candidate not in suggestions:
            suggestions.append(candidate)
        if len(suggestions) >= limit:
            break
    return suggestions


def get_command_alias_count() -> int:
    """获取当前注册的指令别名总数"""
    return (sum(len(module_commands) for module_commands in __commands__.values()) -
            get_command_count())


def get_module_count() -> int:
    """获取当前注册的模块总数"""
    return len(__modules__)


def get_all_modules_info() -> list[tuple[str, str]]:
    """获取当前注册的模块信息"""
    all_modules_info = []
    for name, version in __modules__.items():
        if isinstance(version, Callable):
            version = version()
        all_modules_info.append((name, version))

    all_modules_info.sort()
    return all_modules_info
