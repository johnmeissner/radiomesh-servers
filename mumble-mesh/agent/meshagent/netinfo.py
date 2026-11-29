"""Read an interface's IPv4 address (Linux), e.g. NetBird's wt0."""
import fcntl
import socket
import struct

SIOCGIFADDR = 0x8915


def interface_ipv4(iface: str) -> str | None:
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(s.fileno(), SIOCGIFADDR, struct.pack("256s", iface[:15].encode()))
        return socket.inet_ntoa(packed[20:24])
    except OSError:
        return None
    finally:
        s.close()
