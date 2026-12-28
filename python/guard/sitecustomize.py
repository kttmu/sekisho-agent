"""
エージェントが起動した Python を監視する（WR-12-04, WR-07-08）。PYTHONPATH に入れると、起動時に自動で読み込まれる。

  outside : 許可した範囲の外を読み書き・一覧する操作。常に止める
            許可した範囲の中でも、.sekisho と .git への書き込みは常に止める（テストが自分で作った下位の .git を除く）
  ask     : ファイルの削除、git の変更操作、パッケージの操作、外部プログラムの起動。
            ユーザーがまだ承認していない実行（SEKISHO_GUARD_MODE=ask）では止め、理由を記録する

止めた内容は SEKISHO_GUARD_LOG に1行ずつ書く。誤操作を防ぐためのもので、悪意のあるコードを封じ込めるサンドボックスではない。
"""
import os
import re
import sys


def _install():
    import json
    import tempfile
    import threading

    bases = json.loads(os.environ["SEKISHO_GUARD_SCOPE"])
    asking = os.environ.get("SEKISHO_GUARD_MODE") == "ask"
    log = os.environ.get("SEKISHO_GUARD_LOG", "")

    def norm(p):
        return os.path.normcase(os.path.realpath(p))

    def under(p, folders):
        return any(p == f or p.startswith(f if f.endswith(os.sep) else f + os.sep) for f in folders)

    scope = [norm(b) for b in bases]
    writable = scope + [norm(tempfile.gettempdir())]
    here = norm(os.path.dirname(__file__))
    system = [os.environ.get(k) for k in ("SystemRoot", "ProgramFiles", "ProgramFiles(x86)", "ProgramData")]
    if os.name != "nt":
        system += ["/usr", "/lib", "/lib64", "/etc", "/dev", "/proc", "/sys", "/opt", "/bin"]
    readable = {norm(p) for p in [*sys.path, sys.prefix, sys.base_prefix, sys.exec_prefix, *system] if p}
    # 作業フォルダの親にあたるものは、読み取り可能な場所に含めない
    readable = writable + [here] + [p for p in readable if not under(scope[0], [p]) or p in scope]
    created = set()
    checked = {}
    state = threading.local()

    def stop(kind, reason):
        if log:
            fd = os.open(log, os.O_WRONLY | os.O_APPEND | os.O_CREAT)
            try:
                os.write(fd, (json.dumps([kind, reason], ensure_ascii=False) + "\n").encode("utf-8"))
            finally:
                os.close(fd)
        raise PermissionError("Sekisho Agent: " + reason)

    def path_of(value, dir_fd=-1):
        if value is None:
            return os.getcwd()
        if isinstance(value, int):
            return None
        p = os.fsdecode(value)
        if isinstance(dir_fd, int) and dir_fd >= 0 and not os.path.isabs(p):
            p = os.path.join(os.path.realpath("/proc/self/fd/%d" % dir_fd), p)
        return p

    def protect(full, shown):
        for base in scope:
            if not under(full, [base]):
                continue
            here_ = base.rstrip(os.sep)
            for i, part in enumerate(full[len(here_):].strip(os.sep).split(os.sep)):
                here_ += os.sep + part
                name = part.lower()
                if name in (".sekisho", ".m365agent") or (name == ".git" and (i == 0 or (os.path.lexists(here_) and here_ not in created))):
                    stop("outside", "書き込みできない場所です: %s" % shown)

    def check(value, write, dir_fd=-1):
        p = path_of(value, dir_fd)
        if p is None or p.lower() in ("nul", "con", "conin$", "conout$", os.devnull) or p.startswith("\\\\.\\"):
            return None
        full = norm(p)
        key = (full, write)
        if key not in checked:
            if len(checked) > 5000:
                checked.clear()
            checked[key] = under(full, writable if write else readable)
        if not checked[key]:
            hint = ""
            if os.path.basename(full) in ("pytest.ini", ".pytest.ini", "pyproject.toml", "tox.ini", "setup.cfg"):
                hint = "。作業フォルダに pytest.ini を置くと、親フォルダの設定を探さなくなります"
            stop("outside", "アクセスを許可していない場所です: %s%s" % (p, hint))
        if write:
            protect(full, p)
        return full

    def delete(value, dir_fd=-1):
        full = check(value, True, dir_fd)
        if asking and full and full not in created and under(full, scope):  # 一時フォルダの削除は対象外
            stop("ask", "ファイルの削除: %s" % path_of(value, dir_fd))

    def command(args):
        """外部プログラムの起動。Python は監視が引き継がれるものだけを許す"""
        if isinstance(args, (str, bytes)):
            text = os.fsdecode(args)
            words = [a or b for a, b in re.findall(r'"([^"]*)"|(\S+)', text)]
        else:
            words = [os.fsdecode(a) for a in args]
            text = " ".join(words)
        if not words:
            return
        name = re.sub(r"\.exe$", "", os.path.basename(words[0].replace("\\", "/")).lower())
        low = [w.lower() for w in words[1:]]
        if name == "cmd" and low and low[-1] == "ver":
            return
        if re.match(r"^(python[\d.]*w?|py)$", name):
            flags = []
            for w in words[1:]:
                if not w.startswith("-") or w in ("-c", "-m", "-"):
                    break
                flags.append(w)
            if not any(re.match(r"^-[a-zA-Z]*[IES]", f) for f in flags):
                if "-m" in low and low[low.index("-m") + 1:][:1] in (["pip"], ["ensurepip"]):
                    stop("ask", "パッケージの操作: " + text[:200])
                return
        if name == "git" and low and low[0] in ("status", "diff", "log", "rev-parse", "show", "ls-files", "--version") \
                and not any(w.startswith(("--output", "--ext-diff")) for w in low):
            return
        kind = "git の操作" if name == "git" else "パッケージの操作" if re.match(r"^(pip[\d.]*|npm|uv|conda|poetry)$", name) \
            else "外部プログラムの起動"
        stop("ask", kind + ": " + text[:200])

    def hook(event, args):
        if getattr(state, "busy", False):
            return
        state.busy = True
        try:
            if event == "open":
                path, mode, flags = args
                if isinstance(mode, str):
                    write = any(c in mode for c in "wax+")
                else:
                    write = bool((flags or 0) & (os.O_WRONLY | os.O_RDWR | os.O_CREAT))
                full = check(path, write)
                if write and full and not os.path.lexists(full):
                    created.add(full)
            elif event in ("os.listdir", "os.scandir", "os.chdir"):
                check(args[0], False)
            elif event == "os.mkdir":
                full = check(args[0], True, args[2])
                if full and not os.path.lexists(full):
                    created.add(full)
            elif event in ("os.remove", "os.rmdir"):
                delete(args[0], args[1])
            elif event == "os.rename":
                src = check(args[0], True, args[2])
                dst = check(args[1], True, args[3])
                if src in created:
                    created.add(dst)
                elif asking and src and dst and under(src, scope) and not under(dst, scope):
                    stop("ask", "ファイルの移動（許可範囲の外へ）: %s" % args[0])
            elif event in ("os.link", "os.symlink"):
                check(args[0], True)
                check(args[1], True)
            elif event == "os.truncate":
                check(args[0], True)
            elif event == "sqlite3.connect":
                if args[0] and args[0] != ":memory:" and not os.fsdecode(args[0]).startswith("file:"):
                    check(args[0], True)
            elif asking:
                if event == "subprocess.Popen":
                    if args[3] is not None and "SEKISHO_GUARD_SCOPE" not in {
                            os.fsdecode(k).upper() for k in args[3]}:
                        stop("ask", "監視の設定を外したプログラムの起動: %s" % (args[1],))
                    command(args[1] if args[1] else [args[0]])
                    state.checked_popen = True
                elif event == "_winapi.CreateProcess":
                    # このイベントのコマンド文字列は壊れていることがあるため、呼び出し元で判断する
                    known, state.checked_popen = getattr(state, "checked_popen", False), False
                    caller = sys._getframe(1)
                    if not known and os.path.basename(caller.f_code.co_filename) != "popen_spawn_win32.py":
                        stop("ask", "外部プログラムの起動（CreateProcess）")
                elif event in ("os.exec", "os.posix_spawn"):
                    command(args[1])
                elif event == "os.spawn":
                    command(args[2])
                elif event == "os.system":
                    command(["shell", os.fsdecode(args[0])])
                elif event in ("os.startfile", "os.startfile/2"):
                    command([str(args[0])])
                elif event == "import" and str(args[0]) == "pip._internal":
                    stop("ask", "パッケージの操作: pip")
        finally:
            state.busy = False

    sys.addaudithook(hook)


if os.environ.get("SEKISHO_GUARD_SCOPE"):
    _install()

# 利用者の環境に別の sitecustomize があれば、続けて読み込む
_here = os.path.normcase(os.path.dirname(os.path.abspath(__file__)))
_path = sys.path[:]
_self = sys.modules.pop("sitecustomize", None)
sys.path[:] = [p for p in sys.path if os.path.normcase(os.path.abspath(p or ".")) != _here]
try:
    import sitecustomize  # noqa: F401
except ImportError:
    if _self is not None:
        sys.modules["sitecustomize"] = _self
finally:
    sys.path[:] = _path
