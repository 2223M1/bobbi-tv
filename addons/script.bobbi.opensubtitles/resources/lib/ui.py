# Modified for bobbi portability and explicit credentials, 2026-10-19.
"""Manual source picker. Load the selected inspected file into the same playback."""
import hashlib
import os
from pathlib import Path
import re
import stat
import tempfile
import time

from resources.lib.context import ContextUnavailable, capture, search_query, text
from bobbi_platform.instance_lock import InstanceLock


OPERATION_SECONDS = 20.0
MAX_BYTES = 8 * 1024 * 1024
HEADING = "找中文字幕 · OpenSubtitles"


def _tr(msg_id, zh_text, en_text):
    try:
        from bobbi_platform.i18n import tr
        return tr(msg_id, zh_text, en_text, addon_id="script.bobbi.opensubtitles")
    except Exception:
        return zh_text


def _heading():
    return _tr(32002, HEADING, "Find Subtitles · OpenSubtitles")


class AlreadyRunning(RuntimeError):
    pass


def _private_directory(path):
    path = Path(path)
    if not path.is_absolute() or any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("PRIVATE_DIRECTORY_REQUIRED")
    path.mkdir(mode=0o700, parents=True, exist_ok=True)
    info = path.stat()
    if (not stat.S_ISDIR(info.st_mode)
            or (os.name == "posix" and (info.st_mode & 0o022 or info.st_uid != os.getuid()))):
        raise ValueError("PRIVATE_DIRECTORY_REQUIRED")
    return path


class InvocationLock:
    """The lock inode is never unlinked: all Kodi interpreters share one lock."""
    def __init__(self, directory):
        self.directory, self.lock = directory, None

    def __enter__(self):
        directory = _private_directory(self.directory)
        path = directory / "manual-source.lock"
        self.lock = InstanceLock(path)
        try:
            self.lock.acquire()
            info = os.fstat(self.lock.fd)
            if (not stat.S_ISREG(info.st_mode) or
                    (os.name == 'posix' and (info.st_uid != os.getuid() or info.st_mode & 0o077))):
                raise ValueError("PRIVATE_LOCK_REQUIRED")
        except (BlockingIOError, PermissionError) as error:
            self.lock.close()
            raise AlreadyRunning('ALREADY_RUNNING') from error
        except BaseException:
            self.lock.close()
            raise
        return self

    def __exit__(self, *unused):
        if self.lock is not None:
            self.lock.close()
            self.lock = None


class Guard:
    def __init__(self, visit, monitor, progress, clock=time.monotonic, current=lambda: True):
        self.visit, self.monitor, self.progress = visit, monitor, progress
        self.clock, self.next_read, self.stopped = clock, 0.0, False
        self.current = current

    def __call__(self, force=False):
        if self.stopped:
            return True
        if self.current() is not True or self.monitor.abortRequested() or (self.progress and self.progress.iscanceled()):
            self.stopped = True
        elif force or self.clock() >= self.next_read:
            self.next_read = self.clock() + 0.25
            self.stopped = not self.visit.current()
        return self.stopped


def readable_alias(result, context, root, cancelled=lambda: False):
    """Publish a human-readable immutable copy; original hash object is retained."""
    if cancelled():
        raise ContextUnavailable("PLAYBACK_CHANGED")
    directory = _private_directory(root)
    source = Path(result.get("path", ""))
    digest, size = result.get("sha256"), result.get("bytes")
    if (source.parent != directory or source.suffix not in {".srt", ".ass", ".ssa", ".vtt"}
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)
            or type(size) is not int or not 0 < size <= MAX_BYTES
            or result.get("sync_verified") is not False):
        raise ValueError("DOWNLOAD_DESCRIPTOR_INVALID")
    info = source.lstat()
    if (not stat.S_ISREG(info.st_mode) or info.st_size != size or info.st_dev != directory.stat().st_dev
            or (os.name == "posix" and (info.st_mode & 0o222 or info.st_uid != os.getuid()))):
        raise ValueError("DOWNLOAD_FILE_INVALID")
    with source.open("rb") as handle:
        raw = handle.read(MAX_BYTES + 1)
    if len(raw) != size or hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("DOWNLOAD_HASH_CHANGED")
    title = text(context.get("showtitle") or context.get("title"), 64)
    title = re.sub(r"[^\w .()（）-]", "_", title).strip(" .") or "影片"
    episode = " S{:02d}E{:02d}".format(context["season"], context["episode"]) if context.get("mode") == "tv" else ""
    year = " {}".format(context["year"]) if context.get("year") else ""
    language = {"zh-tw": "繁中", "zh-Hant": "繁中", "zh-cn": "简中", "ze": "中英双语"}.get(result.get("language"), "中文")
    if result.get("bilingual") is True and not language.endswith("双语"):
        language += "双语"
    suffix = "{}{}-{}-{}{}".format(year, episode, language, digest[:8], source.suffix)
    title_budget = 240 - len(suffix.encode("utf-8"))
    title = title.encode("utf-8")[:title_budget].decode("utf-8", "ignore").rstrip(" .") or "影片"
    name = title + suffix
    try:
        os.fsencode(name)
        return _publish_alias(directory, name, raw, digest, cancelled, source)
    except UnicodeEncodeError:
        # Some embedded Kodi interpreters use ASCII for filesystem calls.
        # Only change the display copy's filename, never its bytes or root.
        if cancelled():
            raise ContextUnavailable("PLAYBACK_CHANGED")
        name = "subtitle-" + digest[:32] + source.suffix
        return _publish_alias(directory, name, raw, digest, cancelled, source)


def _publish_alias(directory, name, raw, digest, cancelled, source):
    from bobbi_core.subtitle_candidates import trim_cache, touch_cache
    target = directory / name
    if target.exists() or target.is_symlink():
        info = target.lstat()
        if (not stat.S_ISREG(info.st_mode) or info.st_size != len(raw)
                or (os.name == "posix" and (info.st_mode & 0o222 or info.st_uid != os.getuid()))
                or hashlib.sha256(target.read_bytes()).hexdigest() != digest):
            raise ValueError("ALIAS_COLLISION")
        if cancelled():
            raise ContextUnavailable("PLAYBACK_CHANGED")
        touch_cache(target)
        return target
    trim_cache(directory, len(raw), lambda: not cancelled(), keep=source)
    fd, temporary = tempfile.mkstemp(prefix=".manual-source-", dir=str(directory))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(raw)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, 0o444)
        if cancelled():
            raise ContextUnavailable("PLAYBACK_CHANGED")
        if os.name == 'nt':
            os.rename(temporary, target)  # Windows rename never overwrites.
        else:
            os.link(temporary, target)  # Atomic no-replace.
    finally:
        if os.path.exists(temporary):
            if os.name == 'nt':
                os.chmod(temporary, 0o600)
            os.unlink(temporary)
    return target


def _label(candidate):
    label = text(candidate.get("title") or candidate.get("label") or candidate.get("release"), 150)
    label = label.replace("[", "［").replace("]", "］") or _tr(32003, "中文字幕", "Chinese Subtitles")
    language = {"zh-cn": (32015, "简中", "Simplified"), "zh-tw": (32016, "繁中", "Traditional"),
                "ze": (32017, "中英双语", "Chinese & English")}.get(candidate.get("language"))
    return _tr(32004, "%s  ·  %s", "%s  ·  %s") % (
        label, _tr(*language) if language else _tr(32005, "中文", "Chinese")
    )


def _failure(error):
    reason = str(getattr(error, "reason", str(error)))
    if reason == "PROVIDER_NOT_CONFIGURED":
        return _tr(32006, "请在插件设置中填写 API Key", "Enter your API Key in add-on settings.")
    if reason == "READ_ONLY_RPC_UNAVAILABLE":
        return _tr(32007, "播放器不支持字幕搜索", "This player cannot search for subtitles.")
    if reason in {"NO_ACTIVE_PLAYBACK", "DURATION_UNAVAILABLE"}:
        return _tr(32008, "请先开始播放影片", "Start playing a video first.")
    if reason in {"PLAYBACK_CHANGED", "CANCELLED", "CANCELLED_OR_DEADLINE"}:
        return _tr(32009, "已取消字幕搜索", "Subtitle search cancelled.")
    if reason in {"MEDIA_CONTEXT_UNAVAILABLE", "CONTEXT_INVALID"}:
        return _tr(32010, "请检查片名或集数", "Check the title or episode number.")
    if "LIMIT" in reason or "QUOTA" in reason or "429" in reason:
        return _tr(32011, "已达次数上限，请稍后重试", "Limit reached. Try again later.")
    if "TIMEOUT" in reason or "DEADLINE" in reason:
        return _tr(32012, "字幕服务超时，请重试", "Subtitle service timed out. Try again.")
    if "AUTH" in reason:
        return _tr(32013, "登录失败，请检查字幕设置", "Sign-in failed. Check subtitle settings.")
    return _tr(32014, "字幕加载失败，请重试", "Could not load subtitles. Try again.")


def _completion_message(result):
    remaining = result.get("remaining")
    if not result.get("cached") and type(remaining) is int and remaining >= 0:
        return _tr(32018, "字幕已加载，还可下载 %d 次", "Subtitles loaded. %d downloads left.") % remaining
    return _tr(32028, "字幕已加载", "Subtitles loaded.")


def run(rpc, dialogs, progress_factory, monitor, provider_factory, state_directory,
        root, visit, *, clock=time.monotonic, lock_factory=InvocationLock, current=lambda: True, hash_local=False):
    """Only an explicit choice can load an inspected file, once per invocation."""
    heading = _heading()

    def notice(message):
        # Empty and failed searches need no decision. Never hold the video,
        # foreground focus or the invocation lock waiting for an OK button.
        if not monitor.abortRequested() and current() is True:
            dialogs.notification(heading, message, time=5500, sound=False)

    try:
        if current() is not True:
            return 'cancelled'
        with lock_factory(state_directory):
            context = capture(rpc, visit, hash_local=hash_local)
            provider = provider_factory(state_directory)
            shared = getattr(provider, "shared_search", False) is True
            if shared:
                heading = _tr(32027, "找中文字幕", "Find Chinese Subtitles")
            prompt = _tr(32022, "按片名搜索", "Search by Title")
            ask = not context["title"] and (shared or not any(context.get(k) for k in ("tmdb", "imdb", "moviehash")))
            while True:
                if ask:
                    query = dialogs.input(prompt, context.get("_manual_query") or context["title"])
                    if not query or not current() or monitor.abortRequested() or not visit.current():
                        return "cancelled"
                    search_query(context, query)
                progress = progress_factory()
                progress.create(heading, _tr(32020, "正在搜索字幕", "Searching for subtitles"))
                guard = Guard(visit, monitor, progress, clock, current)
                try:
                    choices = provider.search(context, clock() + OPERATION_SECONDS, guard)
                    if guard(force=True):
                        return "cancelled"
                finally:
                    progress.close()
                if not isinstance(choices, list) or len(choices) > 20 or any(not isinstance(c, dict) for c in choices):
                    raise ValueError("PROVIDER_CANDIDATES_INVALID")
                if not choices:
                    if not ask and not context.get("tmdb") and not context.get("imdb"):
                        ask = True
                        continue
                    notice(_tr(32021, "未找到中文字幕", "No Chinese subtitles found."))
                    return "empty"
                selected = dialogs.select(heading, [_label(c) for c in choices] + [prompt])
                if (type(selected) is not int or not 0 <= selected <= len(choices)
                        or not current() or not visit.current() or monitor.abortRequested()):
                    return "cancelled"
                if selected < len(choices):
                    break
                ask = True
            progress = progress_factory()
            progress.create(heading, _tr(32023, "正在加载字幕", "Loading subtitles"))
            guard = Guard(visit, monitor, progress, clock, current)
            try:
                result = provider.download(choices[selected], context,
                                           clock() + OPERATION_SECONDS, guard, root)
                if guard(force=True):
                    return "cancelled"
                alias = readable_alias(result, context, root, lambda: guard(force=True))
                if guard(force=True):
                    return "cancelled"
            finally:
                progress.close()
            # Progress closure can dispatch Kodi events, including a new selection.
            if not current() or monitor.abortRequested() or not visit.current():
                return "cancelled"
            checked = readable_alias(result, context, root, lambda: not current())
            if checked == alias and current() and not monitor.abortRequested() and visit.load(checked):
                notice(_completion_message(result))
                return "loaded"
            return "cancelled"
    except AlreadyRunning:
        notice(_tr(32026, "正在搜索字幕", "Subtitle search in progress."))
        return "busy"
    except (ContextUnavailable, RuntimeError, ValueError, TypeError, OSError) as error:
        notice(_failure(error))
        return "failed"
