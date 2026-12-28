"""Chat client with two switchable backends behind one interface.

  mode="copilot" (default): Microsoft 365 Copilot Chat in Edge (Playwright sync API)
  mode="claude"           : Claude Code CLI (`claude -p`), used as a text-only chat

Compatible with CopilotClient, CopilotResult, Selectors and ask()/ask_many().
Browser DOM is not a public API; selectors and completion signals require live validation.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Callable, Iterable, Optional

if TYPE_CHECKING:  # imported in start(), so that claude mode works without playwright
    from playwright.sync_api import BrowserContext, Page

__all__ = ["CopilotClient", "CopilotResult", "Selectors", "CopilotError",
           "LoginRequired", "PromptRejected", "SendFailed", "ReplyTimeout", "MODES"]

MODES = ("copilot", "claude")
MODE_ENV = "COPILOT_CLIENT_MODE"
LOG_ENV = "COPILOT_CLIENT_LOG"  # ログの出力先（省略時はこのファイルと同じフォルダの copilot_debug.log）

LOG = logging.getLogger("copilot_client")
if not LOG.handlers:
    handler = logging.FileHandler(os.environ.get(LOG_ENV) or Path(__file__).resolve().parent / "copilot_debug.log",
                                  encoding="utf-8")
    handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    LOG.addHandler(handler)
LOG.setLevel(logging.INFO)
LOG.propagate = False


class CopilotError(Exception):
    pass


class LoginRequired(CopilotError):
    pass


class PromptRejected(CopilotError):
    pass


class SendFailed(CopilotError):
    pass


class ReplyTimeout(CopilotError):
    pass


@dataclass
class Selectors:
    chat_url: str = "https://m365.cloud.microsoft/chat"
    # Narrow the input to editable elements, and exclude nested code editors at runtime.
    input: str = "div[role='textbox'][contenteditable='true'], [contenteditable='true'][role='textbox']"
    reply: str = "[data-testid='copilot-message-reply-div']"
    send: str = ("button[aria-label*='送信'], button[aria-label*='Send'], "
                 "button[title*='送信'], button[title*='Send'], [data-testid*='send' i]")
    generating: str = ("button[aria-label*='停止'], button[aria-label*='Stop'], "
                       "button[title*='停止'], button[title*='Stop']")


@dataclass
class CopilotResult:
    prompt: str
    answer: str = ""
    ok: bool = True
    error: Optional[str] = None
    elapsed_sec: float = 0.0
    timestamp: str = field(default_factory=lambda: datetime.now().isoformat(timespec="seconds"))
    new_chat_started: bool = False
    send_method: str = ""

    def to_dict(self) -> dict:
        return asdict(self)


# The observer runs in the page's main document. Its revision counter is independent
# of the number of rendered replies (which may remain constant during virtualisation).
_OBSERVER_JS = r"""(sel) => {
  if (window.__cpReplyObserver) window.__cpReplyObserver.disconnect();
  const state = {revision: 0, replySelector: sel};
  const touchesReply = (node) => {
    if (!node) return false;
    const el = node.nodeType === 1 ? node : node.parentElement;
    if (!el) return false;
    try { return !!(el.matches(sel) || el.closest(sel) || el.querySelector(sel)); }
    catch (_) { return false; }
  };
  window.__cpReplyObserver = new MutationObserver(records => {
    if (records.some(r => touchesReply(r.target) ||
        [...r.addedNodes].some(touchesReply) || [...r.removedNodes].some(touchesReply))) {
      state.revision++;
    }
  });
  window.__cpReplyState = state;
  window.__cpReplyObserver.observe(document.documentElement,
      {subtree:true, childList:true, characterData:true});
  return state.revision;
}"""

_STATE_JS = r"""([reply, generating, inputSel, sendSel]) => {
  const visible = el => !!el && el.getClientRects().length > 0;
  const rs = [...document.querySelectorAll(reply)];
  const gs = [...document.querySelectorAll(generating)];
  const inputs = [...document.querySelectorAll(inputSel)];
  const sends = [...document.querySelectorAll(sendSel)];
  const last = rs.length ? rs[rs.length-1] : null;
  return {
    count: rs.length,
    text: last ? (last.innerText || '') : '',
    revision: window.__cpReplyState ? window.__cpReplyState.revision : -1,
    generating: gs.some(visible),
    inputReady: inputs.some(el => visible(el) && !el.closest('.scriptor-codeblock-virtualized')),
    sendEnabled: sends.some(el => visible(el) && !el.disabled && el.getAttribute('aria-disabled') !== 'true')
  };
}"""


def _in_code_fence(text: str) -> bool:
    """コードブロックが閉じていないか。開始と同じ個数以上の ` だけの行を、終了とみなす"""
    ticks = 0
    for line in text.splitlines():
        if ticks:
            if re.fullmatch(r"\s*`{%d,}\s*" % ticks, line):
                ticks = 0
        else:
            m = re.match(r"\s*(`{3,})[^`]*$", line)
            ticks = len(m.group(1)) if m else 0
    return ticks > 0


def _resolve_mode(mode: Optional[str]) -> str:
    value = (mode or os.environ.get(MODE_ENV) or "copilot").strip().lower()
    if value not in MODES:
        raise ValueError(f"mode は {' / '.join(MODES)} のいずれかを指定してください: {value!r}")
    return value


def _find_claude(explicit: Optional[Path | str]) -> str:
    """Explicit path -> PATH -> native installer location -> binary bundled with the VS Code extension."""
    if explicit:
        found = shutil.which(str(explicit))
        if not found:
            raise CopilotError(f"Claude Code CLI が見つかりません: {explicit}")
        return found
    exe = "claude.exe" if os.name == "nt" else "claude"
    found = shutil.which("claude") or shutil.which(str(Path.home() / ".local" / "bin" / exe))
    if found:
        return found
    bundled = [p for d in (".vscode", ".vscode-insiders", ".cursor", ".antigravity")
               for p in (Path.home() / d / "extensions").glob(f"anthropic.claude-code-*/resources/native-binary/{exe}")]
    if bundled:
        def version(p: Path) -> list[int]:
            m = re.search(r"claude-code-(\d+(?:\.\d+)*)", str(p))
            return [int(x) for x in m.group(1).split(".")] if m else []
        return str(max(bundled, key=version))
    raise CopilotError("Claude Code CLI が見つかりません。インストールするか、claude_path で場所を指定してください")


class _ClaudeCli:
    """One conversation at a time through `claude -p`; turns are continued with --resume.

    The CLI has no MCP servers and no user/project customisation. By default it has no tools
    either. With read_dir it may use Read/Grep/Glob inside that directory and read_extra, except for files
    matching .env* or read_deny. It can never change files or run commands on its own.
    """

    # Kept to plain ASCII without quotes or newlines: it may pass through cmd.exe (claude.cmd).
    SYSTEM_PROMPT = ("You are a chat assistant. You have no tools. Reply with text only, "
                     "and follow the output format requested in the messages exactly.")
    READ_PROMPT = ("You are a coding assistant. Use your read-only tools to inspect the working directory; "
                   "never guess file contents. You cannot edit files or run commands yourself. "
                   "End with a reply that follows the output format requested in the messages exactly.")

    def __init__(self, path: str, model: Optional[str], read_dir: Optional[Path | str] = None,
                 read_deny: Iterable[str] = (), on_tool: Optional[Callable[[dict], None]] = None,
                 read_extra: Iterable[Path | str] = ()):
        self.path, self.model = path, model
        self.read_dir = Path(read_dir).resolve() if read_dir else None
        self.read_deny = ["**/.env*", *read_deny]
        self.read_extra = [str(p) for p in read_extra]
        for p in self.read_extra:  # these pass through cmd.exe when the CLI is claude.cmd
            if not Path(p).is_absolute() or re.search(r'["&|<>^%!\r\n]', p):
                raise CopilotError(f"読み取りを許可するフォルダに使えない文字があるか、絶対パスではありません: {p!r}")
        for pattern in self.read_deny:
            if not pattern.strip() or re.search(r'["&|<>^%!()\r\n]', pattern):
                raise CopilotError(f"読み取りを禁止するパターンに使えない文字があります: {pattern!r}")
        self.on_tool = on_tool or (lambda event: None)
        self.session_id: Optional[str] = None
        # --restricted confines both the tools and the expansion of "@path" in a prompt to the
        # working directory, so without read_dir it must be an empty one. --resume is per directory.
        self.cwd = self.read_dir or Path(tempfile.gettempdir()) / "copilot_client_claude"
        self.cwd.mkdir(parents=True, exist_ok=True)

    def _spawn(self, args: list[str]) -> subprocess.Popen:
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        try:
            return subprocess.Popen([self.path, *args], cwd=self.cwd, stdin=subprocess.PIPE,
                                    stdout=subprocess.PIPE, stderr=subprocess.PIPE, creationflags=flags)
        except OSError as e:
            raise SendFailed(f"Claude Code CLI を起動できません: {e}") from e

    def _run(self, args: list[str], stdin: str, timeout: float) -> tuple[int, str, str]:
        proc = self._spawn(args)
        try:
            out, err = proc.communicate(stdin.encode("utf-8"), timeout=timeout)
        except BaseException as e:  # includes KeyboardInterrupt: never leave the CLI running
            self._kill(proc)
            if isinstance(e, subprocess.TimeoutExpired):
                raise ReplyTimeout(f"{timeout:g}秒以内に Claude Code CLI の返信が完了しませんでした") from e
            raise
        return proc.returncode, out.decode("utf-8", "replace"), err.decode("utf-8", "replace")

    def _run_stream(self, args: list[str], stdin: str, timeout: float) -> tuple[int, str, str]:
        """Like _run, but handles the stream-json events as they arrive. Returns the final result event."""
        proc = self._spawn(args)
        expired = threading.Event()
        errors: list[bytes] = []

        def feed() -> None:
            try:
                proc.stdin.write(stdin.encode("utf-8"))
                proc.stdin.close()
            except OSError:
                pass  # the CLI has already exited; its exit code tells why

        def expire() -> None:
            expired.set()
            self._end(proc)

        workers = [threading.Thread(target=feed, daemon=True),
                   threading.Thread(target=lambda: errors.append(proc.stderr.read()), daemon=True)]
        timer = threading.Timer(timeout, expire)
        timer.daemon = True
        result, other, calls = "", [], {}
        try:
            timer.start()
            for w in workers:
                w.start()
            for raw in proc.stdout:
                line = raw.decode("utf-8", "replace")
                try:
                    event = json.loads(line)
                except ValueError:
                    other.append(line)
                    continue
                if isinstance(event, dict) and event.get("type") == "result":
                    result = line
                else:
                    self._report_tools(event, calls)
            proc.wait()
        except BaseException:
            self._end(proc)
            raise
        finally:
            timer.cancel()
            for w in workers:
                if w.ident:
                    w.join(5)
        if expired.is_set() and not result:
            raise ReplyTimeout(f"{timeout:g}秒以内に Claude Code CLI の返信が完了しませんでした")
        return proc.returncode, result or "".join(other), b"".join(errors).decode("utf-8", "replace")

    def _report_tools(self, event, calls: dict) -> None:
        """Pair each tool call with its result and pass it to on_tool: name, input, ok, output"""
        message = event.get("message") if isinstance(event, dict) else None
        content = message.get("content") if isinstance(message, dict) else None  # some events carry a string
        for block in content if isinstance(content, list) else ():
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                calls[block.get("id")] = block
            elif block.get("type") == "tool_result" and block.get("tool_use_id") in calls:
                call = calls.pop(block["tool_use_id"])
                output = block.get("content")
                if isinstance(output, list):
                    output = "\n".join(str(x.get("text", "")) for x in output if isinstance(x, dict))
                self.on_tool({"name": call.get("name", ""), "input": call.get("input") or {},
                              "ok": not block.get("is_error"), "output": str(output or "")})

    @staticmethod
    def _end(proc: subprocess.Popen) -> None:
        if os.name == "nt":  # claude.cmd starts a child process, so end the whole tree
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                           capture_output=True, creationflags=subprocess.CREATE_NO_WINDOW)
        if proc.poll() is None:
            proc.kill()

    @classmethod
    def _kill(cls, proc: subprocess.Popen) -> None:
        cls._end(proc)
        proc.communicate()

    def logged_in(self) -> bool:
        _, out, _ = self._run(["auth", "status"], "", 60)
        try:
            return bool(json.loads(out)["loggedIn"])
        except (ValueError, KeyError, TypeError):
            return True  # unknown output: let ask() report the actual problem

    def ask(self, prompt: str, timeout: float) -> str:
        args = ["-p", "--strict-mcp-config", "--safe-mode", "--restricted", "--disable-slash-commands"]
        if self.read_dir:
            args += ["--output-format", "stream-json", "--verbose", "--permission-prompts", "none",
                     "--tools", "Read,Grep,Glob", "--disallowedTools", *(f"Read({p})" for p in self.read_deny),
                     *(["--add-dir", *self.read_extra] if self.read_extra else []),
                     "--system-prompt", self.READ_PROMPT]
        else:
            args += ["--output-format", "json", "--tools", "", "--system-prompt", self.SYSTEM_PROMPT]
        if self.model:
            args += ["--model", self.model]
        if self.session_id:
            args += ["--resume", self.session_id]
        if prompt.startswith("/"):
            prompt = "\n" + prompt  # otherwise the CLI takes it as a slash command
        code, out, err = (self._run_stream if self.read_dir else self._run)(args, prompt, timeout)
        try:
            data = json.loads(out)
        except ValueError:
            data = None
        if not isinstance(data, dict):
            detail = (err.strip() or out.strip())[-500:]
            raise SendFailed(f"Claude Code CLI がエラーで終了しました (code {code}): {detail}")
        answer = str(data.get("result") or "")
        if data.get("is_error") or code:
            detail = answer or data.get("subtype") or err.strip()[-500:]
            if data.get("api_error_status") == 401 or "/login" in answer:
                raise LoginRequired(f"Claude Code CLI にログインしてください: {detail}")
            raise SendFailed(f"Claude Code CLI がエラーを返しました: {detail}")
        if not answer.strip():
            raise CopilotError("Claude Code CLI の返信が空でした")
        self.session_id = data.get("session_id") or self.session_id
        return answer


class CopilotClient:
    def __init__(self, profile_dir: Path | str = Path.home() / "edge_copilot_pw_profile", *,
                 selectors: Optional[Selectors] = None, headless: bool = False,
                 login_wait_sec: int = 300, first_reply_sec: int = 300,
                 stable_sec: float = 5.0, max_reply_sec: int = 300,
                 type_delay_ms: int = 15, debug_dir: Optional[Path | str] = None,
                 prompt_filter: Optional[Callable[[str], str]] = None,
                 on_login_required: Optional[Callable[[], None]] = None,
                 mode: Optional[str] = None, claude_path: Optional[Path | str] = None,
                 claude_model: Optional[str] = None, settle_sec: float = 1.0,
                 claude_read_dir: Optional[Path | str] = None, claude_read_deny: Iterable[str] = (),
                 on_claude_tool: Optional[Callable[[dict], None]] = None,
                 claude_read_extra: Iterable[Path | str] = ()):
        self.claude_read_extra = list(claude_read_extra)
        self.settle_sec = settle_sec
        self.claude_read_dir = claude_read_dir
        self.claude_read_deny = list(claude_read_deny)
        self.on_claude_tool = on_claude_tool
        self._input_timing: dict = {}
        self._mode = _resolve_mode(mode)
        self.claude_path = claude_path
        self.claude_model = claude_model
        self._claude: Optional[_ClaudeCli] = None
        self.profile_dir = Path(profile_dir)
        self.sel = selectors or Selectors()
        self.headless = headless
        self.login_wait_sec = login_wait_sec
        self.first_reply_sec = first_reply_sec
        self.stable_sec = stable_sec
        self.max_reply_sec = max_reply_sec
        self.type_delay_ms = type_delay_ms
        self.debug_dir = Path(debug_dir) if debug_dir else None
        self.prompt_filter = prompt_filter
        self.on_login_required = on_login_required or self._default_login_notice
        self.history: list[CopilotResult] = []
        self._pw = None
        self._ctx: Optional[BrowserContext] = None
        self._page: Optional[Page] = None
        self._chat_open = False

    @property
    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        """Switch the backend. If started, the new backend is started; the next ask() opens a new chat."""
        mode = _resolve_mode(mode)
        if mode == self._mode:
            return
        started = bool(self._ctx or self._claude)
        self.close()
        self._mode = mode
        if started:
            self.start()

    def start(self) -> "CopilotClient":
        if self._ctx or self._claude:
            return self
        if self._mode == "claude":
            self._claude = _ClaudeCli(
                _find_claude(self.claude_path), self.claude_model, self.claude_read_dir, self.claude_read_deny,
                lambda event: self.on_claude_tool and self.on_claude_tool(event),
                self.claude_read_extra)
            LOG.info("claude_cli path=%s", self._claude.path)
            return self
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        try:
            self._ctx = self._pw.chromium.launch_persistent_context(
                user_data_dir=str(self.profile_dir), channel="msedge",
                headless=self.headless, no_viewport=True)
            self._page = self._ctx.pages[0] if self._ctx.pages else self._ctx.new_page()
        except Exception:
            self._pw.stop()
            self._pw = None
            raise
        return self

    def close(self) -> None:
        try:
            if self._ctx:
                self._ctx.close()
        finally:
            if self._pw:
                self._pw.stop()
            self._ctx = self._pw = self._page = self._claude = None
            self._chat_open = False

    def __enter__(self) -> "CopilotClient":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.close()

    def _default_login_notice(self) -> None:
        if self._mode == "claude":
            cli = self._claude.path if self._claude else "claude"
            print(f'[CopilotClient] ターミナルで次を実行してログインしてください: & "{cli}" auth login', flush=True)
        else:
            print("[CopilotClient] Edgeでサインインしてください。", flush=True)
        try:
            import winsound
            winsound.Beep(1000, 500)
        except Exception:
            pass

    def _require_started(self) -> None:
        if not self._claude and not (self._ctx and self._page):
            raise CopilotError("start() または with 文で起動してください")

    def _input_box(self):
        # Use a visible, non-code-editor textbox; fail closed on ambiguity.
        boxes = self._page.locator(self.sel.input)
        candidates = []
        for i in range(boxes.count()):
            b = boxes.nth(i)
            if b.is_visible() and b.evaluate("el => !el.closest('.scriptor-codeblock-virtualized')"):
                candidates.append(b)
        if len(candidates) != 1:
            raise SendFailed(f"チャット入力欄を一意に特定できません: {len(candidates)}件。Selectors.inputを調整してください")
        return candidates[0]

    def _input_visible(self, timeout_ms: int) -> bool:
        end = time.monotonic() + timeout_ms / 1000
        while time.monotonic() < end:
            try:
                self._input_box()
                return True
            except SendFailed:
                time.sleep(0.3)
        return False

    def _wait_ready(self) -> bool:
        if self._input_visible(8000):
            return False
        self.on_login_required()
        if not self._input_visible(self.login_wait_sec * 1000):
            raise LoginRequired(f"{self.login_wait_sec}秒以内に入力欄が見つかりません")
        return True

    def login(self) -> None:
        self._require_started()
        if self._claude:
            self._login_claude()
            return
        self._page.goto(self.sel.chat_url, wait_until="domcontentloaded")
        self._wait_ready()
        self._chat_open = True

    def _login_claude(self) -> None:
        if not self._claude.logged_in():
            self.on_login_required()
            deadline = time.monotonic() + self.login_wait_sec
            while not self._claude.logged_in():
                if time.monotonic() >= deadline:
                    raise LoginRequired(f"{self.login_wait_sec}秒以内に Claude Code CLI へのログインが完了しませんでした")
                time.sleep(3)
        self._claude.session_id = None
        self._chat_open = True

    def new_chat(self) -> None:
        if self._claude and self._chat_open:  # login already checked; just drop the conversation
            self._claude.session_id = None
            return
        self.login()

    def _ask_claude(self, prompt: str, new_chat: bool, result: CopilotResult) -> None:
        if new_chat or not self._chat_open:
            self.new_chat()
            result.new_chat_started = True
        result.send_method = "claude"
        try:
            result.answer = self._claude.ask(prompt, self.max_reply_sec)
        except LoginRequired:
            self._chat_open = False  # check the login again on the next ask()
            raise
        LOG.info("claude_reply_ok length=%d", len(result.answer))

    def _state(self) -> dict:
        return self._page.evaluate(_STATE_JS,
            [self.sel.reply, self.sel.generating, self.sel.input, self.sel.send])

    def _type(self, box, text: str) -> None:
        try:
            box.click()
            for i, line in enumerate(text.split("\n")):
                if line:
                    box.press_sequentially(line, delay=self.type_delay_ms)
                if i < text.count("\n"):
                    box.press("Shift+Enter")
        except Exception as e:
            raise SendFailed(f"入力に失敗: {e}") from e

    def _submit(self, box) -> str:
        buttons = self._page.locator(self.sel.send)
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            for i in range(buttons.count()):
                b = buttons.nth(i)
                if b.is_visible() and b.is_enabled() and b.get_attribute("aria-disabled") != "true":
                    b.click()
                    return "button"
            time.sleep(0.2)
        # Do not press Enter blindly: it can create a newline or submit to a wrong control.
        raise SendFailed("送信ボタンが有効になりません。Selectors.sendを確認してください")

    def ask(self, prompt: str, new_chat: bool = False) -> CopilotResult:
        self._require_started()
        started = time.monotonic()
        result = CopilotResult(prompt=prompt)
        try:
            if self.prompt_filter:
                prompt = self.prompt_filter(prompt)
            if self._claude:
                self._ask_claude(prompt, new_chat, result)
            else:
                self._ask_browser(prompt, new_chat, result)
        except Exception as e:
            result.ok = False
            result.error = f"{type(e).__name__}: {e}"
            result.elapsed_sec = round(time.monotonic() - started, 1)
            self.history.append(result)
            LOG.exception("ask_failed")
            self._save_debug("ask_failed")
            raise
        result.elapsed_sec = round(time.monotonic() - started, 1)
        self.history.append(result)
        return result

    def _ask_browser(self, prompt: str, new_chat: bool, result: CopilotResult) -> None:
        if new_chat or not self._chat_open:
            self.new_chat()
            result.new_chat_started = True
        elif self._wait_ready():
            self.new_chat()
            result.new_chat_started = True

        # Wait for a previous generation to finish before typing another turn.
        self._wait_previous_generation()
        self._page.evaluate(_OBSERVER_JS, self.sel.reply)
        before = self._state()
        LOG.info("before_send count=%d length=%d revision=%d", before['count'], len(before['text']), before['revision'])
        box = self._input_box()
        self._input_timing = {}
        started = time.monotonic()
        self._type(box, prompt)
        typed = time.monotonic()
        result.send_method = self._submit(box)
        self._confirm_sent(box, before)
        LOG.info("input_timing chars=%d %stype_total=%.2f submit=%.2f", len(prompt),
                 "".join(f"{k}={v:.2f} " for k, v in self._input_timing.items()),
                 typed - started, time.monotonic() - typed)
        LOG.info("submitted method=%s", result.send_method)
        result.answer = self._wait_reply(before)
        LOG.info("reply_ok length=%d", len(result.answer))

    def _confirm_sent(self, box, before: dict) -> None:
        """Clicking can succeed before the page is ready to handle it, leaving the text in the input box.
        Click once more if nothing happened, then fail instead of waiting for a reply that never comes."""
        def accepted() -> bool:
            state = self._state()
            if state["generating"] or state["revision"] > before["revision"]:
                return True
            try:
                return not box.inner_text(timeout=1000).strip()
            except Exception:  # the box was replaced: the page moved on
                return True

        for last in (False, True):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if accepted():
                    return
                time.sleep(0.2)
            if not last:
                LOG.warning("submit_retry")
                self._submit(box)
        raise SendFailed("送信ボタンを押しましたが、文が入力欄に残っています。Copilotの画面で送信できるか確認してください")

    def _wait_previous_generation(self) -> None:
        # A visible stop button is a strong busy signal; its absence is not proof of completion.
        deadline = time.monotonic() + min(60, self.max_reply_sec)
        while time.monotonic() < deadline:
            if not self._state()['generating']:
                return
            time.sleep(0.5)
        raise ReplyTimeout("前回の生成停止ボタンが消えません")

    def _wait_reply(self, before: dict) -> str:
        started = time.monotonic()
        first_deadline = started + self.first_reply_sec
        deadline = started + self.max_reply_sec
        detected = False
        last_text = ""
        last_change = started
        observed_generating = False
        stopped_at = started  # when the stop button was first seen to be gone
        was_generating = False
        last_log = 0.0
        while time.monotonic() < deadline:
            state = self._state()
            now = time.monotonic()
            if state['generating']:
                observed_generating = True
            elif was_generating:
                stopped_at = now
            was_generating = state['generating']
            # Count or text changes are accepted only if the DOM has mutated since send.
            # This prevents simply returning the previous turn's reply.
            changed = (state['count'] > before['count'] or
                       (state['text'] and state['text'] != before['text']))
            if changed and state['revision'] > before['revision']:
                detected = True
            if detected:
                if state['text'] != last_text:
                    last_text = state['text']
                    last_change = now
                # Once the stop button has been seen and is gone, a short quiet period is enough.
                # Without that signal, or with an unclosed code fence, wait longer.
                if not observed_generating:
                    quiet = max(self.stable_sec, 8.0)
                elif _in_code_fence(last_text):
                    quiet = max(self.stable_sec, 6.0)
                else:
                    quiet = self.settle_sec
                if last_text and not state['generating'] and now - max(last_change, stopped_at) >= quiet:
                    return last_text
            if now - last_log >= 5:
                LOG.info("wait elapsed=%.1f before=%d current=%d revision=%d detected=%s generating=%s length=%d",
                         now-started, before['count'], state['count'], state['revision'], detected,
                         state['generating'], len(state['text']))
                last_log = now
            if not detected and now >= first_deadline:
                raise ReplyTimeout("新しい返信を検出できません。セレクター、送信状態、DOM更新を確認してください")
            time.sleep(0.25)
        raise ReplyTimeout("返信を検出しましたが、完了条件を満たしませんでした" if detected else "返信を検出できませんでした")

    def ask_many(self, prompts: list[str], new_chat_each: bool = True) -> list[CopilotResult]:
        results = []
        for prompt in prompts:
            try:
                results.append(self.ask(prompt, new_chat=new_chat_each))
            except LoginRequired:
                raise
            except Exception as e:
                results.append(self.history[-1] if self.history else CopilotResult(prompt=prompt, ok=False, error=str(e)))
        return results

    def _save_debug(self, tag: str) -> None:
        if not (self.debug_dir and self._page):
            return
        try:
            self.debug_dir.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            self._page.screenshot(path=str(self.debug_dir / f"{stamp}_{tag}.png"))
            (self.debug_dir / f"{stamp}_{tag}.html").write_text(self._page.content(), encoding="utf-8")
        except Exception:
            LOG.exception("debug_capture_failed")

    @staticmethod
    def save_results(results: list[CopilotResult], path: Path | str) -> Path:
        path = Path(path)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.suffix.lower() == ".json":
            path.write_text(json.dumps([r.to_dict() for r in results], ensure_ascii=False, indent=2), encoding="utf-8")
        else:
            with path.open("a", encoding="utf-8") as f:
                for r in results:
                    f.write("##########\n■質問\n" + r.prompt + "\n")
                    f.write("##########\n■返答\n" + (r.answer if r.ok else f"[エラー] {r.error}") + "\n")
                    f.write("##########\n\n")
        return path