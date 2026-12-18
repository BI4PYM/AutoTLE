#!/usr/bin/env python3
"""把 AutoTLE 的输出文件/文件夹通过 FTP 上传到服务器。

默认上传脚本所在目录（即 AutoTLE 文件夹）下的内容:
    ./AutoTLE.txt
    ./satellites/（递归上传，包含子文件夹和空文件夹）

默认服务器（与 FileZilla 截图一致）:
    ftp.qsl.net:21
    显式 FTP over TLS（服务器不支持时自动回退为明文 FTP）
    远程目录 /autotle/（所有远程路径统一转为小写）

账号和密码来自一条 Windows 环境变量 AUTOTLE_FTP，格式为“用户名:密码”:
    setx AUTOTLE_FTP "你的用户名:你的密码"
设置后需要重新打开终端。密码中可以包含冒号，用户名不能包含冒号。
也可以用 --env-name 指定其他环境变量名。

示例（把本脚本放在 AutoTLE 文件夹内运行）:
    python upload_ftp.py
    python upload_ftp.py --dry-run
    python upload_ftp.py logs.txt satellitelists
    python upload_ftp.py ..\\other.txt ..\\folder
    python upload_ftp.py AutoTLE.txt satellites --remote-dir /autotle/

未显式指定路径时，脚本读取自身所在目录下的 AutoTLE.txt 和 satellites/；
显式传入的相对路径也按脚本所在目录解析，绝对路径不受影响。
每个文件/文件夹会在远程目录下保持原有层级，但远程路径统一转为小写，例如
satellites/AutoTLE.csv 会变为 /autotle/satellites/autotle.csv。
"""

from __future__ import annotations

import argparse
import ftplib
import os
import posixpath
import ssl
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Iterable, List, Optional, Sequence, Tuple


SCRIPT_DIR = Path(__file__).resolve().parent
DEFAULT_SOURCES = ("./AutoTLE.txt", "./satellites/")
DEFAULT_HOST = "ftp.qsl.net"
DEFAULT_PORT = 21
DEFAULT_REMOTE_DIR = "/autotle/"
CREDENTIALS_ENV = "AUTOTLE_FTP"
BLOCK_SIZE = 64 * 1024


class ConfigError(Exception):
    """本地参数或环境变量有误。"""


class LoginError(Exception):
    """服务器拒绝了 FTP 登录。"""


class SessionReusingFTP_TLS(ftplib.FTP_TLS):
    """数据通道复用控制连接的 TLS 会话。

    vsftpd 的 require_ssl_reuse=YES（默认开启）要求数据连接复用控制连接的
    TLS 会话；Python 标准 FTP_TLS 默认不复用，会报：
        522 SSL connection failed; session reuse required
    """

    def ntransfercmd(self, cmd, rest=None):
        conn, size = ftplib.FTP.ntransfercmd(self, cmd, rest)
        if self._prot_p:
            conn = self.context.wrap_socket(
                conn,
                server_hostname=self.host,
                session=self.sock.session,
            )
        return conn, size


@dataclass(frozen=True)
class Transfer:
    local: Path
    remote: str
    is_dir: bool


def normalize_remote_dir(value: str) -> str:
    """返回不带末尾斜杠、全小写的远程 POSIX 绝对路径。"""
    path = value.strip().replace("\\", "/")
    if not path:
        raise ConfigError("远程目录不能为空。")
    path = posixpath.normpath(path)
    if not path.startswith("/"):
        path = "/" + path
    if path.startswith("//"):
        path = "/" + path.lstrip("/")
    return (path.rstrip("/") or "/").lower()


def remote_join(base: str, *parts: str) -> str:
    """拼接远程路径，保持 POSIX 斜杠并统一转为小写。"""
    return posixpath.join(base.lower(), *(part.lower() for part in parts))


def collect_transfers(
    sources: Sequence[str], remote_dir: str, base_dir: Path
) -> List[Transfer]:
    """检查本地路径并生成上传清单；相对路径以 base_dir 为基准。"""
    transfers: List[Transfer] = []

    for raw_source in sources:
        local = Path(raw_source).expanduser()
        if not local.is_absolute():
            local = base_dir / local
        local = local.resolve()
        if not local.exists():
            raise ConfigError(f"找不到本地路径：{local}")
        if not local.is_file() and not local.is_dir():
            raise ConfigError(f"不是普通文件或文件夹：{local}")

        name = local.name
        if not name:
            raise ConfigError(f"无法确定本地路径的名称：{local}")
        remote_base = remote_join(remote_dir, name)

        if local.is_file():
            transfers.append(Transfer(local, remote_base, False))
            continue

        # os.walk 不跟随文件夹符号链接，避免循环上传。
        for root, dir_names, file_names in os.walk(local, followlinks=False):
            dir_names.sort()
            file_names.sort()
            root_path = Path(root)
            relative = root_path.relative_to(local)
            remote_root = (
                remote_base
                if relative == Path(".")
                else remote_join(remote_base, *relative.parts)
            )

            transfers.append(Transfer(root_path, remote_root, True))
            for file_name in file_names:
                local_file = root_path / file_name
                if local_file.is_file():
                    transfers.append(
                        Transfer(
                            local_file,
                            remote_join(remote_root, file_name),
                            False,
                        )
                    )

    return transfers


def parse_credentials(value: str) -> Tuple[str, str]:
    """解析单条环境变量的“用户名:密码”格式。"""
    value = value.strip("\r\n")
    if (
        len(value) >= 2
        and value[0] == value[-1]
        and value[0] in ("'", '"')
    ):
        value = value[1:-1]

    username, separator, password = value.partition(":")
    username = username.strip()
    if not separator or not username or not password:
        raise ConfigError(
            "凭据格式无效，应为“用户名:密码”（密码中可以有冒号）。"
        )
    return username, password


def load_credentials(env_name: str) -> Tuple[str, str]:
    """从单条 Windows 环境变量读取用户名和密码。"""
    value = os.environ.get(env_name)
    if value is None:
        raise ConfigError(
            f"未设置环境变量 {env_name}。\n"
            "请先在 Windows 中执行（然后重新打开终端）：\n"
            f'    setx {env_name} "你的用户名:你的密码"'
        )
    return parse_credentials(value)


def build_tls_context(insecure: bool) -> ssl.SSLContext:
    """创建 TLS 上下文；默认校验证书和主机名。"""
    context = ssl.create_default_context()
    if insecure:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _close_quietly(ftp: Optional[ftplib.FTP]) -> None:
    if ftp is None:
        return
    try:
        ftp.close()
    except Exception:
        pass


def _plain_session(
    host: str, port: int, timeout: float, username: str, password: str
) -> ftplib.FTP:
    ftp = ftplib.FTP(timeout=timeout)
    try:
        ftp.connect(host, port)
        _login(ftp, username, password)
    except Exception:
        _close_quietly(ftp)
        raise
    return ftp


def _login(ftp: ftplib.FTP, username: str, password: str) -> None:
    try:
        ftp.login(username, password)
    except ftplib.error_perm as exc:
        raise LoginError(f"FTP 登录失败：{exc}") from exc


def connect_and_login(
    host: str,
    port: int,
    timeout: float,
    username: str,
    password: str,
    tls_mode: str,
    insecure_tls: bool,
) -> Tuple[ftplib.FTP, bool]:
    """连接并登录，返回 (连接对象, 是否使用了 TLS)。"""
    if tls_mode == "off":
        return _plain_session(host, port, timeout, username, password), False

    ftps = SessionReusingFTP_TLS(
        context=build_tls_context(insecure_tls), timeout=timeout
    )
    try:
        ftps.connect(host, port)
        ftps.auth()
    except ftplib.Error as exc:
        _close_quietly(ftps)
        if tls_mode != "auto":
            raise
        print(
            f"[提示] 服务器未提供显式 FTP over TLS（{exc}），"
            "将使用明文 FTP。",
            file=sys.stderr,
        )
        return _plain_session(host, port, timeout, username, password), False
    except Exception:
        _close_quietly(ftps)
        raise

    try:
        # 控制连接已经完成 AUTH TLS；login() 不会再次发送 AUTH。
        _login(ftps, username, password)
        try:
            ftps.prot_p()
        except (ftplib.Error, OSError) as exc:
            _close_quietly(ftps)
            if tls_mode != "auto":
                raise
            print(
                f"[提示] 服务器无法启用 TLS 数据通道（{exc}），"
                "将使用明文 FTP。",
                file=sys.stderr,
            )
            return (
                _plain_session(host, port, timeout, username, password),
                False,
            )
    except Exception:
        _close_quietly(ftps)
        raise

    return ftps, True


def ensure_remote_dir(
    ftp: ftplib.FTP, directory: str, known_dirs: Dict[str, None]
) -> None:
    """逐级确认远程目录存在，不存在则创建。"""
    directory = normalize_remote_dir(directory)
    if directory == "/" or directory in known_dirs:
        return

    current = "/"
    for part in [part for part in directory.split("/") if part]:
        current = remote_join(current, part)
        if current in known_dirs:
            continue

        try:
            ftp.cwd(current)
        except ftplib.error_perm:
            try:
                ftp.mkd(current)
            except ftplib.error_perm:
                # 目录可能恰好已由其他人创建；再确认一次。
                ftp.cwd(current)

        known_dirs[current] = None


def upload_transfers(
    ftp: ftplib.FTP,
    transfers: Iterable[Transfer],
    remote_dir: str,
) -> Tuple[int, int]:
    """创建远程目录并上传文件，返回 (文件数, 文件夹数)。"""
    known_dirs: Dict[str, None] = {"/": None}
    ensure_remote_dir(ftp, remote_dir, known_dirs)

    file_count = 0
    dir_count = 0
    for item in transfers:
        if item.is_dir:
            ensure_remote_dir(ftp, item.remote, known_dirs)
            dir_count += 1
            print(f"[DIR ] {item.remote}/")
            continue

        ensure_remote_dir(ftp, posixpath.dirname(item.remote), known_dirs)
        size = item.local.stat().st_size
        with item.local.open("rb") as file_obj:
            ftp.storbinary(
                "STOR " + item.remote, file_obj, blocksize=BLOCK_SIZE
            )
        file_count += 1
        print(f"[OK  ] {item.local} -> {item.remote} ({size} 字节)")

    return file_count, dir_count


def print_plan(transfers: Sequence[Transfer]) -> Tuple[int, int]:
    """打印 dry-run 上传清单。"""
    file_count = 0
    dir_count = 0
    for item in transfers:
        if item.is_dir:
            dir_count += 1
            print(f"[DIR ] {item.local} -> {item.remote}/")
        else:
            file_count += 1
            print(f"[FILE] {item.local} -> {item.remote}")
    return file_count, dir_count


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "将本地文件/文件夹通过 FTP（优先显式 TLS）上传到服务器。"
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "本地相对路径按脚本所在目录解析，省略时使用：\n"
            f"  {'  '.join(DEFAULT_SOURCES)}\n\n"
            f"凭据环境变量 {CREDENTIALS_ENV} 的格式为：用户名:密码\n"
            "示例：setx AUTOTLE_FTP \"用户名:密码\"（执行后需重新打开终端）"
        ),
    )
    parser.add_argument(
        "sources",
        nargs="*",
        metavar="路径",
        help=(
            "要上传的本地文件或文件夹（相对路径按脚本所在目录解析）；"
            "省略时使用 "
            + "、".join(DEFAULT_SOURCES)
        ),
    )
    parser.add_argument(
        "--host", default=DEFAULT_HOST, help=f"FTP 主机（默认 {DEFAULT_HOST}）"
    )
    parser.add_argument(
        "--port",
        type=int,
        default=DEFAULT_PORT,
        help=f"FTP 端口（默认 {DEFAULT_PORT}）",
    )
    parser.add_argument(
        "--remote-dir",
        default=DEFAULT_REMOTE_DIR,
        help=f"服务器上的目标目录（默认 {DEFAULT_REMOTE_DIR}）",
    )
    parser.add_argument(
        "--env-name",
        default=CREDENTIALS_ENV,
        help=f"保存“用户名:密码”的环境变量名（默认 {CREDENTIALS_ENV}）",
    )
    parser.add_argument(
        "--tls",
        choices=("auto", "required", "off"),
        default="auto",
        help=(
            "auto=优先显式 TLS 并在服务器不支持时回退（默认）；"
            "required=必须使用 TLS；off=明文 FTP"
        ),
    )
    parser.add_argument(
        "--insecure-tls",
        action="store_true",
        help="不校验 TLS 证书和主机名（仅用于自签名/证书异常的服务器）",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=30.0,
        help="连接和传输超时秒数（默认 30）",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="只列出将上传的本地/远程路径，不连接服务器",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间。")
    if args.timeout <= 0:
        parser.error("超时时间必须大于 0。")
    if args.insecure_tls and args.tls == "off":
        parser.error("--insecure-tls 只能与 --tls auto 或 --tls required 一起使用。")

    try:
        remote_dir = normalize_remote_dir(args.remote_dir)
        sources = list(args.sources) if args.sources else list(DEFAULT_SOURCES)
        transfers = collect_transfers(sources, remote_dir, SCRIPT_DIR)
    except ConfigError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.dry_run:
        print(f"服务器：{args.host}:{args.port}  远程目录：{remote_dir}/")
        file_count, dir_count = print_plan(transfers)
        print(
            f"共 {file_count} 个文件、{dir_count} 个文件夹；"
            "dry-run 未连接服务器。"
        )
        return 0

    try:
        username, password = load_credentials(args.env_name)
    except ConfigError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2

    if args.insecure_tls:
        print(
            "[警告] 已关闭 TLS 证书和主机名校验，连接可能被中间人攻击。",
            file=sys.stderr,
        )

    ftp: Optional[ftplib.FTP] = None
    try:
        print(f"连接 {args.host}:{args.port} ...")
        ftp, used_tls = connect_and_login(
            args.host,
            args.port,
            args.timeout,
            username,
            password,
            args.tls,
            args.insecure_tls,
        )
        print(
            f"已登录：{'显式 FTP over TLS' if used_tls else '明文 FTP'}；"
            f"用户 {username}；远程目录 {remote_dir}/"
        )
        file_count, dir_count = upload_transfers(ftp, transfers, remote_dir)
    except LoginError as exc:
        print(
            f"错误：{exc}\n"
            f"请检查环境变量 {args.env_name} 中的用户名和密码。",
            file=sys.stderr,
        )
        return 1
    except ssl.SSLError as exc:
        print(
            f"错误：TLS 握手或证书校验失败：{exc}\n"
            "请检查系统时间/证书链；仅在确认服务器可信时，"
            "才可临时尝试 --insecure-tls 或 --tls off。",
            file=sys.stderr,
        )
        return 1
    except (ftplib.Error, OSError, EOFError) as exc:
        print(f"错误：FTP 操作失败：{exc}", file=sys.stderr)
        return 1
    finally:
        if ftp is not None:
            try:
                ftp.quit()
            except Exception:
                _close_quietly(ftp)

    print(f"上传完成：{file_count} 个文件、{dir_count} 个文件夹。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
