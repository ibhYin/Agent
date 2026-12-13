"""让 Django 开发服务器（runserver）能感知「客户端断开」。

为什么需要它：runserver 底层的 wsgiref 在客户端断开时只是吞掉 BrokenPipe 然后
返回，既不关闭响应迭代器，也不把异常抛进生成器。更要命的是**写 socket 探测
不出来**——心跳那十几个字节会稳稳地进内核缓冲区，对端已经没了也照样"写成功"。
实测（curl 断开后每 0.5 秒写一次）：前两次 write=ok，第三次才报错。

能立刻看出断开的是**读**：对请求 socket 做一次非阻塞 recv，客户端还在时返回
"无数据"，断开时返回 EOF（空字节）或 ConnectionResetError。

所以这里给 WSGIRequestHandler.get_environ 打个小补丁，把底层 socket 塞进
environ（键名 raw.socket）。chat/views/stream.py 在心跳时读它来判断连接是否还在。

适用范围：只对 runserver 有效。其他 WSGI/ASGI 服务器（gunicorn / daphne …）
本身就会在断开时关闭响应迭代器，视图里的 finally 已经能处理，不需要这个钩子。
"""
import socket

from django.core.servers.basehttp import WSGIRequestHandler

SOCKET_KEY = "raw.socket"


def _get_environ_with_socket(self):
    environ = _original_get_environ(self)
    try:
        environ[SOCKET_KEY] = self.connection
    except Exception:  # 拿不到就不放：视图那边会退化成只靠心跳
        pass
    return environ


_original_get_environ = WSGIRequestHandler.get_environ


def install() -> None:
    """安装补丁。可重复调用。"""
    if getattr(WSGIRequestHandler.get_environ, "_exposes_socket", False):
        return

    def get_environ(self):
        return _get_environ_with_socket(self)

    get_environ._exposes_socket = True
    WSGIRequestHandler.get_environ = get_environ


def client_disconnected(environ) -> bool:
    """判断请求方是否已经断开。

    用 MSG_PEEK 窥视一个字节：**不消费数据**。普通 recv 会偷吃一个字节，
    要是探测时恰好有数据到达，后面按字节读流的人就会丢字符（测试里抓到过）。
    拿不到 socket 时返回 False（当作仍连接）。
    """
    if environ is None:
        return False
    sock = environ.get(SOCKET_KEY)
    if not isinstance(sock, socket.socket):
        return False
    was_blocking = sock.getblocking()
    try:
        sock.setblocking(False)
        try:
            data = sock.recv(1, socket.MSG_PEEK)
        except (BlockingIOError, InterruptedError):
            return False  # 没数据：客户端还连着
        except OSError:
            return True  # ConnectionResetError 等：对端已经没了
        return data == b""  # EOF：对端正常关闭
    finally:
        try:
            sock.setblocking(was_blocking)
        except OSError:
            pass
