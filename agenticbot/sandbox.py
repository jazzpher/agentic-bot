"""Command execution backends.

* ``docker``      — one ephemeral container per command, workspace mounted at
                    /workspace, no network by default, memory/CPU/pid limits.
                    Strong isolation; requires the docker CLI and a pulled image.
* ``subprocess``  — runs on the host as the server user inside the workspace
                    directory with a scrubbed environment, CPU/file-size/process
                    rlimits (POSIX), a process group that is killed on timeout and
                    a bounded output buffer. **Not** a security boundary: it cannot confine filesystem writes. Network-off execution is fail-closed
                    via a Linux network namespace; unsupported hosts need Docker. The approval
                    heuristics below exist because of that gap.
* ``off``         — run_command is unavailable.
"""
from agenticbot.env import env_get
import dataclasses
import os
import pathlib
import re
import shlex
import shutil
import signal
import subprocess
import sys
import time
from typing import Optional

from agenticbot import config

READ_ONLY_BINARIES = {'ls', 'cat', 'head', 'tail', 'wc', 'grep', 'rg', 'find', 'fd', 'tree', 'file', 'stat', 'du', 'df',
                      'pwd', 'echo', 'printf', 'env', 'which', 'whoami', 'date', 'uname', 'sort', 'uniq', 'cut', 'awk',
                      'sed', 'diff', 'jq', 'less', 'more', 'strings', 'xxd', 'hexdump', 'md5sum', 'sha256sum', 'basename',
                      'dirname', 'readlink', 'type', 'true', 'false', 'test', 'nproc', 'id'}
READ_ONLY_GIT = {'status', 'log', 'diff', 'show', 'branch', 'blame', 'ls-files', 'rev-parse', 'remote', 'tag', 'describe', 'shortlog', 'grep'}
SHELL_META = re.compile(r'(>>?|\||;|&&|\|\||`|\$\(|<\()')
NETWORK_BINARIES = {'curl', 'wget', 'ssh', 'scp', 'sftp', 'nc', 'ncat', 'netcat', 'telnet', 'ftp', 'rsync', 'ping', 'nmap',
                    'pip', 'pip3', 'npm', 'npx', 'pnpm', 'yarn', 'bun', 'cargo', 'go', 'gem', 'composer', 'apt', 'apt-get',
                    'brew', 'conda', 'uv', 'poetry', 'docker', 'kubectl', 'gh', 'aws', 'gcloud', 'az'}
NETWORK_GIT = {'clone', 'fetch', 'pull', 'push', 'ls-remote', 'submodule'}
DESTRUCTIVE = [
    (re.compile(r'(^|[\s;&|])sudo\b'), 'uses sudo'),
    (re.compile(r'(^|[\s;&|])rm\s+(-[a-zA-Z]*r[a-zA-Z]*f|-[a-zA-Z]*f[a-zA-Z]*r)\b'), 'recursive force delete'),
    (re.compile(r'(^|[\s;&|])rm\s+-[a-zA-Z]*r'), 'recursive delete'),
    (re.compile(r'\b(mkfs|fdisk|parted|diskutil)\b'), 'disk formatting/partitioning'),
    (re.compile(r'(^|[\s;&|])dd\s+'), 'raw disk write (dd)'),
    (re.compile(r'\b(shutdown|reboot|halt|poweroff)\b'), 'power control'),
    (re.compile(r'\bchmod\s+(-R\s+)?[0-7]*777\b'), 'world-writable permissions'),
    (re.compile(r'\b(chown|chmod)\s+-R\s+\S+\s+/(\s|$)'), 'recursive permission change at /'),
    (re.compile(r'(curl|wget)[^|]*\|\s*(sudo\s+)?(ba|z|da)?sh\b'), 'pipes a download into a shell'),
    (re.compile(r'\bgit\s+push\s+.*(--force|-f)\b'), 'force push'),
    (re.compile(r'\bgit\s+(reset\s+--hard|clean\s+-[a-z]*f|checkout\s+--\s+\.)'), 'discards uncommitted work'),
    (re.compile(r':\(\)\s*\{\s*:\|:&\s*\};:'), 'fork bomb'),
    (re.compile(r'\b(kill|pkill|killall)\s+(-9\s+)?-1\b'), 'kills all processes'),
    (re.compile(r'>\s*/dev/(sd|nvme|disk)'), 'raw device write'),
    (re.compile(r'\bcrontab\s+-r\b'), 'erases crontab'),
]

# Refused outright, in every policy mode (even full-access + never). Not a complete list: it only catches the
# unmistakably catastrophic forms. Everything else relies on the approval gate and the sandbox backend.
HARDLINE = [
    (re.compile(r'(^|[\s;&|])rm\s+(-[a-zA-Z]+\s+)*(/|~|\$HOME|/\*|~/\*)(\s|$)', re.I), 'deletes the filesystem root or home folder'),
    (re.compile(r'\bmkfs(\.\w+)?\b'), 'formats a disk'),
    (re.compile(r'\bdd\b[^\n]*\bof=/dev/'), 'writes raw data to a disk device'),
    (re.compile(r'>\s*/dev/(sd|nvme|disk|hd)'), 'writes raw data to a disk device'),
    (re.compile(r':\(\)\s*\{\s*:\|:&\s*\};:'), 'is a fork bomb'),
    (re.compile(r'(^|[\s;&|])format\s+[a-z]:', re.I), 'formats a drive'),
    (re.compile(r'(^|[\s;&|])(del|erase)\s+[^\n]*(/s)[^\n]*\b[a-z]:[\\/]*(\s|$)', re.I), 'deletes a whole drive'),
    (re.compile(r'(^|[\s;&|])(rd|rmdir)\s+[^\n]*(/s)[^\n]*\b[a-z]:[\\/]*(\s|$)', re.I), 'deletes a whole drive'),
    (re.compile(r'remove-item\s+[^\n]*-recurse[^\n]*\b[a-z]:\\?(\s|$)', re.I), 'deletes a whole drive'),
    (re.compile(r'\b(diskpart|bcdedit|cipher\s+/w)\b', re.I), 'changes disks or the boot configuration'),
    (re.compile(r'(curl|wget)[^|\n]*\|\s*(sudo\s+)?(ba|z|da)?sh\b'), 'pipes a download into a shell'),
    (re.compile(r'(iwr|invoke-webrequest|irm|invoke-restmethod)[^|\n]*\|\s*(iex|invoke-expression)\b', re.I), 'pipes a download into PowerShell'),
]


def hardline_reason(command):
    """Reason string for commands that are always refused, else None."""
    for pattern, reason in HARDLINE:
        if pattern.search(command):
            return 'Refused: this command ' + reason + '. It is blocked in every policy mode.'
    return None


@dataclasses.dataclass
class CommandResult:
    stdout: str
    stderr: str
    exit_code: Optional[int]
    duration: float
    timed_out: bool = False
    truncated: bool = False
    backend: str = ''
    isolated: bool = False
    stopped: bool = False

    def render(self):
        parts = []
        if self.stdout:
            parts.append(self.stdout.rstrip('\n'))
        if self.stderr:
            parts.append('[stderr]\n' + self.stderr.rstrip('\n'))
        status = 'exit code %s' % self.exit_code if self.exit_code is not None else 'no exit code'
        if self.stopped:
            status = 'STOPPED by user after %.1fs (process group killed)' % self.duration
        elif self.timed_out:
            status = 'TIMED OUT after %.0fs (process group killed)' % self.duration
        tail = '[%s · %.1fs · %s%s%s]' % (status, self.duration, self.backend,
                                         '' if self.isolated else ' · no isolation',
                                         ' · output truncated' if self.truncated else '')
        return ('\n'.join(parts) + '\n' if parts else '(no output)\n') + tail


def tokens(command):
    try:
        return shlex.split(command)
    except ValueError:
        return command.split()


def destructive_reason(command):
    for pattern, reason in DESTRUCTIVE:
        if pattern.search(command):
            return 'Command ' + reason + '.'
    return None


def is_read_only_command(command):
    if SHELL_META.search(command):
        return False
    toks = tokens(command)
    if not toks:
        return False
    head = os.path.basename(toks[0])
    if head == 'git':
        return len(toks) > 1 and toks[1] in READ_ONLY_GIT
    if head in ('python', 'python3') and len(toks) >= 3 and toks[1] == '-c' and 'open(' not in toks[2] and 'import os' not in toks[2]:
        return False  # Python one-liners can do anything; keep them under approval in read-only mode.
    return head in READ_ONLY_BINARIES


def uses_network(command):
    toks = tokens(command)
    if not toks:
        return False
    for i, tok in enumerate(toks):
        head = os.path.basename(tok)
        if head in NETWORK_BINARIES:
            return True
        if head == 'git' and i + 1 < len(toks) and toks[i + 1] in NETWORK_GIT:
            return True
    return bool(re.search(r'https?://', command))


# Windows-style references. shlex (POSIX mode) eats backslashes, so these scan the raw command text.
WIN_DRIVE = re.compile(r'(?<![A-Za-z0-9_])[A-Za-z]:(?![A-Za-z0-9_/\\.-]*://)')   # C:\x, C:/x and drive-relative C:x
WIN_UNC = re.compile(r'(^|[\s"\'=(])(\\\\|//)[^\s/\\]')                     # \\server\share, //server/share
WIN_ENV = re.compile(r'%[A-Za-z_]+%|\$env:|\$\{?env:', re.I)                    # %USERPROFILE%, $env:APPDATA
WIN_UP = re.compile(r'(^|[\s"\'=\\/])\.\.([\\/]|$|\s|"|\')')                     # ..\x, ..\
WIN_ROOT = re.compile(r'(^|[\s"\'=])\\(?![\\])[^\s]')                              # \Windows\x (drive root of current drive)


def escapes_workspace(command, root):
    """Best-effort: absolute paths outside the workspace, ~ or cd .. style escapes, Windows drive/UNC paths."""
    root = str(root) if re.match(r'^[A-Za-z]:[\\/]', str(root)) else str(pathlib.Path(root).resolve())
    if WIN_UNC.search(command) or WIN_ENV.search(command) or WIN_UP.search(command) or WIN_ROOT.search(command):
        return True
    for m in WIN_DRIVE.finditer(command):
        rest = command[m.start():]
        # A path inside the workspace root is fine (Windows hosts: root looks like C:\\Users\\x\\ws).
        norm = rest.replace('\\', '/').lower()
        if not norm.startswith(root.replace('\\', '/').lower() + '/') and norm.rstrip('"\' ') != root.replace('\\', '/').lower():
            return True
    for tok in tokens(command):
        if tok.startswith('~'):
            return True
        if tok.startswith('/') and not tok.startswith(root) and not tok.startswith('/dev/null') and not tok.startswith('/workspace'):
            if re.match(r'^/(usr|bin|sbin|lib|opt|etc|proc|sys|tmp|var|home|root|Users|mnt|media|srv|boot|dev)(/|$)', tok) or tok == '/':
                return True
        if tok in ('..', '../') or tok.startswith('../') or '/../' in tok:
            return True
    return False


def command_environment(cwd):
    """Keep ordinary package installs out of the running bot's environment.

    This is accidental-install protection, not a filesystem security boundary.
    """
    env_path = env_get('PATH', '/usr/local/bin:/usr/bin:/bin')
    prefixes = [os.environ.get('VIRTUAL_ENV'), os.environ.get('CONDA_PREFIX')]
    if sys.prefix != sys.base_prefix:
        prefixes.append(sys.prefix)
    blocked = {str(pathlib.Path(p, d).absolute()) for p in prefixes if p for d in ('bin', 'Scripts')}
    paths = [p for p in env_path.split(os.pathsep) if p and str(pathlib.Path(p).absolute()) not in blocked]
    local = pathlib.Path(cwd, '.venv', 'Scripts' if os.name == 'nt' else 'bin')
    if local.is_dir():
        paths.insert(0, str(local))
    return {'PATH': os.pathsep.join(paths), 'HOME': str(cwd), 'LANG': 'C.UTF-8',
            'LC_ALL': 'C.UTF-8', 'PYTHONIOENCODING': 'utf-8', 'PYTHONDONTWRITEBYTECODE': '1',
            'TERM': 'dumb', 'TMPDIR': str(cwd), 'AGENTICBOT_SANDBOX': 'subprocess',
            'NO_COLOR': '1', 'CI': '1', 'PIP_REQUIRE_VIRTUALENV': 'true',
            'PIP_DISABLE_PIP_VERSION_CHECK': '1'}


_NETNS = {}


def network_namespace_supported():
    """Whether an unprivileged user+network namespace can be created here (probed once)."""
    if 'ok' not in _NETNS:
        ok = False
        if sys.platform.startswith('linux') and shutil.which('unshare'):
            try:
                ok = subprocess.run(['unshare', '--user', '--net', '--', 'true'], stdin=subprocess.DEVNULL,
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5).returncode == 0
            except (OSError, subprocess.SubprocessError):
                ok = False
        _NETNS['ok'] = ok
    return _NETNS['ok']


def offline_command(shell):
    """Network OFF, enforced by the kernel where it can be: a fresh user+network namespace.

    No uid mapping is needed (file ownership stays the caller's on the host) and loopback stays down.
    Filesystem access is still NOT isolated. Where namespaces are unavailable (Windows, macOS, locked-down
    Linux) the command is returned unchanged and callers must say network is not enforced.
    """
    if network_namespace_supported():
        return ['unshare', '--user', '--net', '--'] + shell
    return shell


class _WinJob:
    """Windows Job Object attached to a subprocess so TerminateJobObject kills the entire process tree."""

    def __init__(self, proc):
        self.handle = None
        self._k32 = None
        if os.name != 'nt':
            return
        try:
            import ctypes
            k32 = ctypes.windll.kernel32
            k32.CreateJobObjectW.argtypes = [ctypes.c_void_p, ctypes.c_wchar_p]
            k32.CreateJobObjectW.restype = ctypes.c_void_p
            k32.AssignProcessToJobObject.argtypes = [ctypes.c_void_p, ctypes.c_void_p]
            k32.AssignProcessToJobObject.restype = ctypes.c_int
            k32.TerminateJobObject.argtypes = [ctypes.c_void_p, ctypes.c_uint]
            k32.TerminateJobObject.restype = ctypes.c_int
            k32.CloseHandle.argtypes = [ctypes.c_void_p]
            k32.CloseHandle.restype = ctypes.c_int
            job = k32.CreateJobObjectW(None, None)
            if not job:
                return
            if not k32.AssignProcessToJobObject(job, int(proc._handle)):
                k32.CloseHandle(job)
                return
            self.handle = job
            self._k32 = k32
        except Exception:  # noqa: BLE001
            self.handle = None

    def terminate(self):
        if self.handle and self._k32 is not None:
            return bool(self._k32.TerminateJobObject(self.handle, 1))
        return False

    def close(self):
        if self.handle and self._k32 is not None:
            handle, self.handle = self.handle, None
            try:
                self._k32.CloseHandle(handle)
            except Exception:  # noqa: BLE001
                pass


class SubprocessBackend:
    name = 'subprocess'
    isolated = False

    def available(self):
        return True

    def run(self, command, cwd, timeout, network=False, read_only=False, stop=None):
        env = command_environment(cwd)
        for key in ('SYSTEMROOT', 'SystemRoot', 'COMSPEC', 'PATHEXT', 'WINDIR', 'TEMP', 'TMP'):
            if key in os.environ:
                env[key] = os.environ[key]
        if network:
            env['AGENTICBOT_NETWORK'] = '1'
        posix = os.name == 'posix'
        shell = ['/bin/sh', '-c', command] if posix else ['cmd', '/d', '/s', '/c', command]
        if posix:
            # Run Python setup only after exec, never in a forked threaded parent.
            helper = str(pathlib.Path(__file__).with_name('_sandbox_exec.py').resolve())
            shell = [sys.executable, helper, str(int(timeout) + 5),
                     str(config.MAX_FILE_BYTES * 4), str(config.SANDBOX_PIDS), *shell]
        if not network:
            shell = offline_command(shell)
        started = time.monotonic()
        popen_kwargs = {'start_new_session': True} if posix else \
            {'creationflags': getattr(subprocess, 'CREATE_NEW_PROCESS_GROUP', 0)}
        proc = subprocess.Popen(shell, cwd=str(cwd), env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.PIPE, **popen_kwargs)
        job = _WinJob(proc)
        timed_out = stopped = False
        deadline = time.monotonic() + timeout
        try:
            while True:
                try:
                    out, err = proc.communicate(timeout=0.2)
                    break
                except subprocess.TimeoutExpired:
                    pass
                if stop is not None and stop.is_set():
                    stopped = True
                elif time.monotonic() >= deadline:
                    timed_out = True
                else:
                    continue
                self._kill(proc, job)
                try:
                    out, err = proc.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    out, err = b'', b''
                break
        finally:
            job.close()
        duration = time.monotonic() - started
        stdout, t1 = _bound(out)
        stderr, t2 = _bound(err, limit=config.COMMAND_MAX_OUTPUT // 4)
        return CommandResult(stdout, stderr, None if (timed_out or stopped) else proc.returncode, duration,
                             timed_out, t1 or t2, self.name, False, stopped)

    @staticmethod
    def _kill(proc, job=None):
        try:
            if os.name == 'posix':
                os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            elif job is not None and job.terminate():
                return
            else:
                res = subprocess.run(['taskkill', '/F', '/T', '/PID', str(proc.pid)],
                                     stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                     stderr=subprocess.DEVNULL, timeout=15)
                if res.returncode != 0:
                    proc.kill()
        except (ProcessLookupError, PermissionError, OSError, subprocess.SubprocessError):
            try:
                proc.kill()
            except OSError:
                pass


class DockerBackend:
    name = 'docker'
    isolated = True

    def __init__(self, image=None):
        self.image = image or config.SANDBOX_IMAGE

    def available(self):
        return shutil.which('docker') is not None

    def _run_args(self, name, mount, network, timeout, command):
        """Build the `docker run` argv (pure, so tests can assert the hardening flags).

        The root filesystem is read-only: only the workspace mount and a small tmpfs
        at /tmp (HOME and TMPDIR point there) can be written. Installing packages into
        the image therefore fails by design; install into the workspace instead
        (`python -m venv .venv && .venv/bin/pip install ...`).
        """
        args = ['docker', 'run', '--rm', '--init', '--name', name,
                '--network', 'bridge' if network else 'none',
                # Reuse a cached image; never pull silently in the middle of a turn.
                '--pull', 'missing',
                '--memory', config.SANDBOX_MEMORY, '--cpus', config.SANDBOX_CPUS, '--pids-limit', str(config.SANDBOX_PIDS),
                '--cap-drop', 'ALL', '--security-opt', 'no-new-privileges',
                '--read-only',
                # Writable scratch space; 1777 so it works under --user <host uid>.
                '--tmpfs', '/tmp:rw,nosuid,size=256m,mode=1777',
                '-v', mount, '-w', '/workspace',
                '-e', 'HOME=/tmp', '-e', 'TMPDIR=/tmp', '-e', 'TERM=dumb', '-e', 'NO_COLOR=1', '-e', 'CI=1',
                '-e', 'PYTHONDONTWRITEBYTECODE=1', '-e', 'PIP_REQUIRE_VIRTUALENV=true',
                '-e', 'PIP_DISABLE_PIP_VERSION_CHECK=1']
        if os.name == 'posix':
            args += ['--user', '%d:%d' % (os.getuid(), os.getgid())]
        # The command's own budget is enforced inside the container with coreutils/busybox `timeout` (SIGKILL,
        # exit 137); the host-side limit below only adds start-up grace (image pull, daemon latency).
        wrapper = ('if command -v timeout >/dev/null 2>&1; then exec timeout -s KILL "$0" sh -c "$1"; '
                   'else exec sh -c "$1"; fi')
        args += [self.image, 'sh', '-c', wrapper, str(int(timeout)), command]
        return args

    def run(self, command, cwd, timeout, network=False, read_only=False, stop=None):
        name = 'agenticbot-' + str(int(time.time() * 1000)) + '-' + str(os.getpid())
        mount = str(pathlib.Path(cwd).resolve()) + ':/workspace' + (':ro' if read_only else ':rw')
        args = self._run_args(name, mount, network, timeout, command)
        started = time.monotonic()
        timed_out = stopped = False
        deadline = time.monotonic() + timeout + 10
        proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        while True:
            try:
                out, err = proc.communicate(timeout=0.2)
                code = proc.returncode
                break
            except subprocess.TimeoutExpired:
                pass
            if stop is not None and stop.is_set():
                stopped = True
            elif time.monotonic() >= deadline:
                timed_out = True
            else:
                continue
            try:
                subprocess.run(['docker', 'kill', name], capture_output=True, timeout=15)
            except Exception:  # noqa: BLE001 - container may already be gone
                pass
            try:
                out, err = proc.communicate(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
            code = proc.returncode
            break
        duration = time.monotonic() - started
        if code in (124, 137) and duration >= timeout - 0.5 and not timed_out and not stopped:
            timed_out = True   # killed by the in-container `timeout`
        if stopped:
            code = None
        stdout, t1 = _bound(out)
        stderr, t2 = _bound(err, limit=config.COMMAND_MAX_OUTPUT // 4)
        if code == 125 and b'docker' in (err or b'').lower():
            stderr = 'Docker could not start the sandbox container (is the daemon running and the image "%s" pulled?).\n' % self.image + stderr
        return CommandResult(stdout, stderr, code, duration, timed_out, t1 or t2, self.name + ':' + self.image, True, stopped)


class DisabledBackend:
    name = 'off'
    isolated = False

    def available(self):
        return False

    def run(self, *a, **k):
        raise RuntimeError('Command execution is disabled (AGENTIC_SANDBOX_BACKEND=off).')


def _bound(raw, limit=None):
    limit = limit or config.COMMAND_MAX_OUTPUT
    text = (raw or b'').decode('utf-8', errors='replace')
    if len(text) <= limit:
        return text, False
    head = limit * 2 // 3
    return text[:head] + '\n…[%d characters omitted]…\n' % (len(text) - limit) + text[-(limit - head):], True


_BACKENDS = {'docker': DockerBackend, 'subprocess': SubprocessBackend, 'off': DisabledBackend}


def get_backend(name=None):
    name = name or config.resolve_sandbox_backend()
    backend = _BACKENDS.get(name, SubprocessBackend)()
    if name == 'docker' and not backend.available():
        backend = SubprocessBackend()
    return backend


def describe():
    backend = get_backend()
    enforced = backend.isolated or (backend.name == 'subprocess' and network_namespace_supported())
    return {'backend': backend.name, 'isolated': backend.isolated, 'image': getattr(backend, 'image', None),
            'python': sys.executable, 'timeout': config.COMMAND_TIMEOUT, 'network_enforced': enforced}
