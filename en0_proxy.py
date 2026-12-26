#!/usr/bin/env python3
"""
sehuatang 专用直连中转代理 (en0-bound CONNECT proxy)

背景：本机系统代理(Shadowrocket)节点异常时，所有境外流量都会 503。
本脚本监听 127.0.0.1:18888，用网卡 en0 的源地址直连目标（绕过 utun 默认路由），
并用公共 DNS (223.5.5.5) 解析真实 IP，作为签到脚本的显式代理。
"""
import socket, socketserver, threading, sys, subprocess, functools, time

DNS = '223.5.5.5'

_en0_cache = {'ip': '', 'ts': 0}

def get_en0():
    now = time.time()
    if _en0_cache['ip'] and now - _en0_cache['ts'] < 60:
        return _en0_cache['ip']
    try:
        ip = subprocess.check_output(['ipconfig', 'getifaddr', 'en0'], timeout=5).decode().strip()
        _en0_cache['ip'] = ip
        _en0_cache['ts'] = now
        return ip
    except Exception:
        return _en0_cache['ip'] or '0.0.0.0'

@functools.lru_cache(maxsize=512)
def resolve(host):
    try:
        out = subprocess.check_output(['dig', '@' + DNS, '+short', host], timeout=8).decode('utf-8', 'replace')
        ips = [l.strip() for l in out.splitlines() if l.strip() and l.strip().replace('.', '').isdigit()]
        if ips:
            return tuple(ips)
    except Exception:
        pass
    return (host,)

class Handler(socketserver.StreamRequestHandler):
    def handle(self):
        try:
            line = self.rfile.readline(65536).decode('latin1').strip()
            if not line:
                return
            parts = line.split()
            if parts[0].upper() != 'CONNECT':
                self.wfile.write(b'HTTP/1.1 405 Method Not Allowed\r\n\r\n')
                return
            hostport = parts[1]
            host, _, port = hostport.partition(':')
            port = int(port or 443)
            en0 = get_en0()
            up = None
            for ip in resolve(host):
                try:
                    up = socket.create_connection((ip, port), timeout=20, source_address=(en0, 0))
                    break
                except Exception:
                    continue
            if up is None:
                self.wfile.write(b'HTTP/1.1 502 Bad Gateway\r\n\r\n')
                return
            self.wfile.write(b'HTTP/1.1 200 Connection Established\r\n\r\n')
            self.wfile.flush()
            def pipe(a, b):
                try:
                    while True:
                        data = a.recv(65536)
                        if not data:
                            break
                        b.sendall(data)
                except Exception:
                    pass
                try:
                    b.shutdown(socket.SHUT_WR)
                except Exception:
                    pass
            t1 = threading.Thread(target=pipe, args=(self.connection, up), daemon=True)
            t2 = threading.Thread(target=pipe, args=(up, self.connection), daemon=True)
            t1.start(); t2.start(); t1.join(); t2.join()
            try:
                up.close()
            except Exception:
                pass
        except Exception:
            pass

class Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

if __name__ == '__main__':
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18888
    print('en0 proxy listening on 127.0.0.1:%d' % port, flush=True)
    Server(('127.0.0.1', port), Handler).serve_forever()
