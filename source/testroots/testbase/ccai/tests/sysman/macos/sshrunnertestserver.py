"""
    A real SSH server for the SSH runner tests (W12 P3): codecraftai-protocol-ssh's
    embedded server (a dependency of codecraftai-interop 1.9.0), run in-process on
    127.0.0.1 and an ephemeral port.

    Its process handler runs exec requests as the current user the way sshd does:
    ``<login shell> -c <command>`` on POSIX, ``cmd.exe /c <command>`` on Windows
    (Windows OpenSSH's default shell).  One user logs in with a password.  The test
    verifies the server's host key from a known_hosts file (the secure default).

    :func:`private_home` points HOME (and USERPROFILE) at an empty directory and
    removes SSH_AUTH_SOCK, so neither SSH library reads the user's ~/.ssh or agent.
"""

import base64
import contextlib
import os
import shutil
import tempfile
import threading

from ccai.interop.protocols.ssh.sshbackend import SSH_BACKENDS as INTEROP_SSH_BACKENDS
from ccai.protocols.ssh.server import (
    AUTH_METHOD_PASSWORD,
    SshAuthResult,
    SshProcessHandler,
    SshServer,
    secrets_equal,
)
from ccai.protocols.ssh.sshhostkeys import format_known_hosts_name
from ccai.protocols.ssh.sshkeys import SshEd25519Key


LOOPBACK = "127.0.0.1"
TEST_USERNAME = "tester"
TEST_PASSWORD = "p3-runner-pw"

#: The interop SSH backends every end-to-end case runs on: every backend the
#: installed interop offers ("paramiko" and "native" in 1.9 and 1.10, "native"
#: alone since 2.0, which removed paramiko).
SSH_BACKENDS = tuple(INTEROP_SSH_BACKENDS)

_HOST_KEY = None
_HOST_KEY_LOCK = threading.Lock()


def _shared_host_key() -> SshEd25519Key:
    """
        :returns: One Ed25519 host key per process.
    """
    global _HOST_KEY
    with _HOST_KEY_LOCK:
        if _HOST_KEY is None:
            _HOST_KEY = SshEd25519Key()
    return _HOST_KEY


class _PasswordProcessHandler(SshProcessHandler):
    """
        The process handler with password authentication for one user.
    """

    def __init__(self, server: "RunnerTestServer", **options):
        SshProcessHandler.__init__(self, **options)
        self._server = server
        return

    def get_allowed_auths(self, username):
        return [AUTH_METHOD_PASSWORD]

    def check_auth_password(self, username, password):
        result = SshAuthResult.DENIED
        if username == self._server.username and secrets_equal(self._server.password, password):
            result = SshAuthResult.SUCCESS
        return result

    def run_exec_request(self, channel, command):
        with self._server.lock:
            self._server.exec_commands.append(command.decode("utf-8", errors="replace"))
        rtnval = SshProcessHandler.run_exec_request(self, channel, command)
        return rtnval


class RunnerTestServer:
    """
        The embedded SSH server for one test (a context manager).

        :ivar port: The listening port, once started.
        :ivar workdir: A private directory: the commands' working directory.
        :ivar known_hosts_path: A known_hosts file with the server's host key.
        :ivar exec_commands: The exec command lines the server received.
        :ivar leftover_threads: The server threads still running after close.
    """

    def __init__(self, username: str = TEST_USERNAME, password: str = TEST_PASSWORD):
        self.username = username
        self.password = password
        self.host_key = _shared_host_key()
        self.lock = threading.Lock()
        self.exec_commands = []
        self.leftover_threads = []
        self.port = None
        self.workdir = None
        self.known_hosts_path = None
        self._server = None
        return

    def start(self) -> "RunnerTestServer":
        self.workdir = os.path.realpath(tempfile.mkdtemp(prefix="ccai-p3-sshd-"))
        options = {"cwd": self.workdir, "kill_grace": 1.0}

        def handler_factory():
            return _PasswordProcessHandler(self, **options)

        self._server = SshServer(handler_factory, [self.host_key], host=LOOPBACK, port=0)
        try:
            _, self.port = self._server.start()
        except BaseException:
            self.close()
            raise

        self.known_hosts_path = os.path.join(self.workdir, "known_hosts")
        name = format_known_hosts_name(LOOPBACK, self.port)
        key_text = base64.b64encode(bytes(self.host_key.as_bytes())).decode("ascii")
        with open(self.known_hosts_path, "w", encoding="ascii") as known_hosts_file:
            known_hosts_file.write("{} {} {}\n".format(name, self.host_key.get_name(), key_text))
        return self

    def close(self):
        server = self._server
        self._server = None
        if server is not None:
            self.leftover_threads = server.close()
        if self.workdir is not None:
            shutil.rmtree(self.workdir, ignore_errors=True)
            self.workdir = None
        return

    def __enter__(self) -> "RunnerTestServer":
        rtnval = self.start()
        return rtnval

    def __exit__(self, ex_type, ex_val, ex_tb) -> bool:
        self.close()
        return False


@contextlib.contextmanager
def private_home():
    """
        Points HOME and USERPROFILE at an empty directory and removes
        SSH_AUTH_SOCK for the duration of the block.
    """
    names = ("HOME", "USERPROFILE", "SSH_AUTH_SOCK")
    saved = {name: os.environ.get(name, None) for name in names}
    home = tempfile.mkdtemp(prefix="ccai-p3-home-")
    try:
        os.environ["HOME"] = home
        os.environ["USERPROFILE"] = home
        os.environ.pop("SSH_AUTH_SOCK", None)
        yield home
    finally:
        for name, value in saved.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value
        shutil.rmtree(home, ignore_errors=True)
    return
