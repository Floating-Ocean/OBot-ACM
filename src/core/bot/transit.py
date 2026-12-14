import datetime
import queue
import threading
import time
from dataclasses import dataclass
from typing import Callable

from apscheduler.triggers.cron import CronTrigger

from src.core.bot.decorator import __commands__, __hooks__, __scheduled_jobs__
from src.core.bot.interact import reply_key_words, no_reply, reply_command_not_found, \
    reply_specified
from src.core.bot.message import RobotMessage, MessageType
from src.core.constants import Constants
from src.core.util.exception import UnauthorizedError

_HOOK_MODULE = "hook"  # 钩子的伪模块名，用于与真实模块的指令区分

_query_queue: dict[str, queue.Queue] = {}
_count_queue: dict[str, queue.Queue] = {}
_work_thread_life: dict[str, int] = {"default.manual": -1}

_block_queue: dict[str, bool] = {}

_terminate_lock = threading.Lock()
_block_lock = threading.Lock()

_TERMINATE_SIGNAL = False
_MAINTAINING_SIGNAL = False


@dataclass(frozen=True)
class MessageID:
    """
    消息的身份，包含所属模块，命令名，是否多线程，指定回复内容
    """
    module: str
    command: str
    multi_thread: bool = False
    specified_reply: str | None = None

    def __eq__(self, other):
        if not isinstance(other, MessageID):
            return NotImplemented
        return self.module == other.module and self.command == other.command

    def __hash__(self):
        return hash((self.module, self.command))


def get_message_id(message: RobotMessage) -> MessageID:
    """
    获取消息的身份
    """
    try:
        content = message.tokens

        if len(content) == 0 and not message.is_guild_public():
            return MessageID("default.manual", "reply_key_words_empty")

        denied_reply = None
        func = content[0].lower()

        for module in __commands__:
            module_commands = __commands__[module]

            for cmd in module_commands:
                starts_with = cmd[-1] == '*' and func.startswith(cmd[:-1])
                if not starts_with and cmd != func:
                    continue

                _, _, is_command, multi_thread, scope = module_commands[cmd]
                if not is_command and (message.is_guild_public() or message.is_group_public()):
                    # 对频道/群聊无at消息的过滤，避免spam
                    continue

                if scope and message.message_type not in scope.types:
                    # 指令限定了对话场景，记录失配回复后继续尝试下一条指令
                    if denied_reply is None:
                        denied_reply = scope.denied_reply
                    continue

                if multi_thread:
                    # 多线程时，同一上下文一个线程
                    return MessageID(module, cmd, True)

                return MessageID(module, cmd)

        # 命中了受限指令但场景失配，按自定义内容回复而不是静默忽略
        if denied_reply is not None:
            return MessageID("default.manual", "reply_specified",
                             specified_reply=denied_reply)

        # 如果是频道/群聊无at消息可能是发错了或者并非用户希望的处理对象
        if message.is_guild_public() or message.is_group_public():
            return MessageID("default.manual", "no_reply")

        if func.startswith('/'):
            return MessageID("default.manual", "reply_not_implemented")

        return MessageID("default.manual", "reply_key_words_func")

    except Exception as e:
        message.report_exception('Core.Transit', e)
        return MessageID("default.manual", "no_reply")


def dispatch_hook_message(message: RobotMessage) -> bool:
    """
    在消息被筛选与指令分发前触发消息钩子，按注册顺序匹配第一个可用的钩子。
    """
    first_token = message.tokens[0].lower() if len(message.tokens) > 0 else ""

    for hook_id, hook_info in __hooks__.items():
        if not hook_info.match_token(first_token):
            continue

        if message.user_permission_level < hook_info.permission_level:
            continue

        if hook_info.scope and message.message_type not in hook_info.scope.types:
            continue

        _enqueue(message, MessageID(_HOOK_MODULE, hook_id, multi_thread=True),
                 notify_queue=False)
        return hook_info.consume

    return False


def dispatch_message(message: RobotMessage):
    """
    分发消息
    """
    if _MAINTAINING_SIGNAL:
        message.reply("O宝维护中，晚点再来吧\n\n"
                      f"OBot's ACM {Constants.core_version}\n"
                      f"{datetime.datetime.now()}\n", modal_words=False)
        return

    _enqueue(message, get_message_id(message))


def _enqueue(message: RobotMessage, message_id: MessageID, notify_queue: bool = True):
    """
    将消息送入对应的工作线程队列
    """
    # 多线程时同一上下文共用一个线程，生命周期为一小时
    worker_id = (f"{message_id.module}_{message.uuid}" if message_id.multi_thread
                 else message_id.module)
    _work_thread_life[worker_id] = 60 * 60 if message_id.multi_thread else -1

    if (worker_id not in _count_queue
            or worker_id not in _query_queue):
        _count_queue[worker_id] = queue.Queue()
        _query_queue[worker_id] = queue.Queue()

        # 启动对应工作线程
        threading.Thread(target=queue_up_handler,
                         args=[worker_id],
                         name=f"Work Thread ({worker_id})").start()

    _count_queue[worker_id].put(1)
    if notify_queue:
        size = _count_queue[worker_id].qsize()
        with _block_lock:
            # 有阻塞通知用户，阻塞原因对用户透明
            if worker_id in _block_queue and _block_queue[worker_id]:
                size += 1
        if size > 1:
            message.reply(f"已加入处理队列，前方还有 {size - 1} 个请求")
    _query_queue[worker_id].put((message, message_id))


def handle_message(message: RobotMessage, message_id: MessageID):
    """
    处理消息
    """
    try:
        if Constants.inst_paused and message_id != MessageID("robot", "/resume_inst"):
            Constants.log.warning("[obot-core] 实例被暂停，弃置消息")
            return

        if message_id.module == _HOOK_MODULE:
            hook_info = __hooks__.get(message_id.command)
            try:
                hook_info.func(message)
            except Exception as e:
                message.report_exception(message_id.command, e)
            return

        fixed_handlers = {
            None: (no_reply, {}),
            MessageID("default.manual", "no_reply"): (no_reply, {}),
            MessageID("default.manual", "reply_specified"): (
                reply_specified,
                {"message": message, "content": message_id.specified_reply}
            ),
            MessageID("default.manual", "reply_not_implemented"): (
                reply_command_not_found,
                {"message": message,
                 "content": "" if len(message.tokens) == 0 else message.tokens[0].lower()}
            ),
            MessageID("default.manual", "reply_key_words_empty"): (
                reply_key_words,
                {"message": message, "content": ""}
            ),
            MessageID("default.manual", "reply_key_words_func"): (
                reply_key_words,
                {"message": message,
                 "content": "" if len(message.tokens) == 0 else message.tokens[0].lower()}
            ),
        }

        if message_id in fixed_handlers:
            handler_func, handler_kwargs = fixed_handlers[message_id]
            handler_func(**handler_kwargs)
            return

        func = message.tokens[0].lower()

        cmd_props = __commands__[message_id.module][message_id.command]
        (original_command, execute_level, _, _, _) = cmd_props

        _check_permission(execute_level, func, message, message_id)

        try:
            starts_with = message_id.command[-1] == '*' and func.startswith(message_id.command[:-1])
            if starts_with:
                name = message_id.command[:-1]
                replaced = func.replace(name, '')
                message.tokens = [name] + ([replaced] if replaced else []) + message.tokens[1:]
            original_command(message)
        except Exception as e:
            message.report_exception(f'{message_id.module}.{message_id.command}', e)

    except Exception as e:
        message.report_exception('Core.Transit', e)


def _check_permission(execute_level, func, message, message_id):
    if message.user_permission_level < execute_level:
        Constants.log.info(f"[obot-core] 操作越权: {message.author_id} "
                           f"试图发起操作 {message_id.command}.")
        raise UnauthorizedError("权限不足，操作被拒绝" if func != "/去死" else "阿米诺斯")

    peeper_conf = Constants.modules_conf.peeper
    if (message_id.module == 'src.module.cp.peeper' and
            message.uuid in peeper_conf['exclude_id']):
        Constants.log.info(f"[obot-core] 操作被禁用: {message.uuid} 内用户"
                           f"试图发起操作 {message_id.command}.")
        raise UnauthorizedError("榜单功能被禁用")

    game_conf = Constants.modules_conf.game
    if (message_id.module.startswith('src.module.game') and
            message.uuid in game_conf['exclude']):
        Constants.log.info(f"[obot-core] 操作被禁用: {message.uuid} 内用户"
                           f"试图发起操作 {message_id.command}.")
        raise UnauthorizedError(game_conf['exclude'][message.uuid])


def clear_message_queue():
    Constants.log.info("[obot-core] 正在清空消息队列")
    global _TERMINATE_SIGNAL
    with _terminate_lock:
        _TERMINATE_SIGNAL = True
    for _, module_query_queue in _query_queue.items():
        while not module_query_queue.empty():
            try:
                queued_message: tuple[RobotMessage, MessageID] = module_query_queue.get_nowait()
                message, _ = queued_message
                message.reply("O宝被爆了！等待一段时间后再试试")
            except queue.Empty:
                break


def _make_scheduled_wrapper(module_name: str, func: Callable, message_type: MessageType | None,
                            target: str | None, block_message_queue: bool, api, loop):
    """为定时任务创建闭包，message_type 为 None 时作为纯定时任务（无 message 参数）"""

    def wrap_block(target_func: Callable):
        def wrapper_func():
            if block_message_queue:
                with _block_lock:
                    _block_queue[module_name] = True
            target_func()
            if block_message_queue:
                with _block_lock:
                    _block_queue[module_name] = False
        return wrapper_func

    if message_type is None:
        def wrapper_empty():
            try:
                func()
            except Exception as e:
                Constants.log.warning(f"[obot-sched] 定时任务 {func.__name__} 执行失败")
                Constants.log.exception(f"[obot-sched] {e}")

        return wrap_block(wrapper_empty)

    setup_map = {
        MessageType.GUILD: lambda rm: rm.setup_active_guild_message(loop, target),
        MessageType.DIRECT: lambda rm: rm.setup_active_direct_message(loop, target),
        MessageType.GROUP: lambda rm: rm.setup_active_group_message(loop, target),
        MessageType.C2C: lambda rm: rm.setup_active_c2c_message(loop, target),
    }

    def wrapper():
        message = RobotMessage(api)
        setup_map[message_type](message)
        try:
            func(message)
        except Exception as e:
            Constants.log.warning(f"[obot-sched] 定时任务 {func.__name__} 执行失败")
            Constants.log.exception(f"[obot-sched] {e}")

    return wrap_block(wrapper)


def activate_scheduled_jobs(api, loop, scheduler) -> int:
    """
        将所有已注册的 @scheduled 任务添加到调度器。
        应在 MyClient.on_ready() 中调用，确保 api/loop 已可用。

        :param api: BotAPI 实例
        :param loop: asyncio 事件循环
        :param scheduler: 已启动的 BlockingScheduler 实例
        :return: 添加的 job 数量
    """

    count = 0
    for module_name, jobs in __scheduled_jobs__.items():
        for job in jobs:
            wrapper = _make_scheduled_wrapper(
                module_name, job.func, job.message_type, job.target,
                job.block_message_queue, api, loop
            )
            trigger = CronTrigger.from_crontab(job.cron)
            job_id = f"sched.{module_name}.{job.func.__name__}.{job.target or 'task'}"
            scheduler.add_job(wrapper, trigger=trigger, id=job_id,
                              replace_existing=True)
            count += 1

    if count > 0:
        Constants.log.info(f"[obot-core] 已激活 {count} 个定时任务")
    return count


def queue_up_handler(worker_id: str):
    Constants.log.info(f"[obot-core] 工作线程 {worker_id} 启动.")

    life = _work_thread_life[worker_id]
    terminate_time = time.time() + life if life >= 0 else -1

    while True:
        if terminate_time != -1 and time.time() >= terminate_time:
            # 生命周期时间到的自动退出
            break

        with _terminate_lock:
            is_terminate = _TERMINATE_SIGNAL
        if is_terminate:
            # 机器人重启时的强制退出
            break

        with _block_lock:
            is_block = worker_id in _block_queue and _block_queue[worker_id]
        if is_block:
            time.sleep(1)
            continue

        try:
            queued_message: tuple[RobotMessage, MessageID] = (
                _query_queue[worker_id].get(timeout=1)  # 这里需要timeout，不然会一直阻塞
            )
            message, message_id = queued_message

            handle_message(message, message_id)
            _count_queue[worker_id].get()
        except queue.Empty:
            Constants.log.debug(f"[obot-core] 工作线程 {worker_id} 内无消息.")

    del _count_queue[worker_id]
    del _query_queue[worker_id]
    Constants.log.info(f"[obot-core] 工作线程 {worker_id} 退出.")
