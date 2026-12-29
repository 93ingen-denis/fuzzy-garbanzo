#!/usr/bin/env python3
"""Golf85 server. Run: python3 server.py [port]   (standard library only)"""
import base64, json, os, queue, re, select, socket, sys, threading, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urljoin

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
GRACE = float(os.environ.get('GRACE', 30))
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'index.html')
lock = threading.RLock()
players, history, seq, next_id = {}, [], 0, 1
invite = None
PASSWORD = '1969'    # asked of everyone who connects from another machine

def packet(m, n=None):
    return ('' if n is None else 'id: %d\n' % n) + 'data: %s\n\n' % json.dumps(m)

def everyone(text):
    for p in players.values():
        if p['q']: p['q'].put(text)

def roster():
    # the first id is the host: the localhost page wins, closed tabs do not count
    live = sorted((p for p in players.values() if p['q']), key=lambda p: (not p['local'], p['id']))
    everyone(packet({'t': 'roster', 'ids': [p['id'] for p in live]}))

def event(m):
    global seq
    with lock:
        if m['t'] == 'start': history.clear()
        seq += 1
        history.append((seq, m))
        everyone(packet(m, seq))

def leave(key, q):
    with lock:
        p = players.get(key)
        if p and p['q'] is None and p['last'] is q:
            del players[key]
            event({'t': 'left', 'id': p['id']})
            roster()
            print('Player %d left' % p['id'], flush=True)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def allowed(self):
        if self.client_address[0] == '127.0.0.1':
            return True
        try:
            kind, data = self.headers.get('Authorization', '').split(None, 1)
            if kind.lower() == 'basic' and base64.b64decode(data).decode().split(':', 1)[1] == PASSWORD:
                return True
        except (ValueError, IndexError):
            pass
        size = self.headers.get('Content-Length', '0')
        if size.isdigit() and int(size) <= 10000:
            self.rfile.read(int(size))
        self.send_response(401)
        self.send_header('WWW-Authenticate', 'Basic realm="Canon Ball password (user name can be anything)"')
        self.send_header('Content-Length', '0')
        self.end_headers()
        return False

    def do_GET(self):
        if not self.allowed(): return
        url = urlparse(self.path)
        if url.path == '/events':
            return self.events(parse_qs(url.query).get('k', [str(id(self))])[0])
        if url.path == '/info':
            body, kind = json.dumps({'url': invite, 'port': PORT}).encode(), 'application/json'
        else:
            with open(PAGE, 'rb') as f: body = f.read()
            kind = 'text/html; charset=utf-8'
        self.send_response(200)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        if not self.allowed(): return
        try:
            size = int(self.headers.get('Content-Length', 0))
            if 0 < size <= 10000:
                m = json.loads(self.rfile.read(size))
                if m['t'] in ('start', 'shot', 'next'): event(m)
        except (ValueError, KeyError, TypeError):
            pass
        self.send_response(200)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def events(self, key):
        global next_id
        q = queue.Queue()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache, no-transform')
        self.end_headers()
        with lock:
            p = players.get(key)
            if not p:
                p = players[key] = {'id': next_id}
                next_id += 1
            p['q'] = p['last'] = q
            p['local'] = self.client_address[0] == '127.0.0.1'
            last = self.headers.get('Last-Event-ID')
            q.put(packet({'t': 'you', 'id': p['id']}, seq if last is None else None))
            if last is not None and last.isdigit():
                for n, m in history:
                    if n > int(last): q.put(packet(m, n))
            roster()
        print('Player %d connected from %s' % (p['id'], self.client_address[0]), flush=True)
        idle = 0
        try:
            while p['q'] is q:
                try:
                    self.wfile.write(q.get(timeout=1).encode())
                    idle = 0
                except queue.Empty:
                    idle += 1
                    if idle >= 15:
                        self.wfile.write(b': ping\n\n')
                        idle = 0
                if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                    break
        except OSError:
            pass
        with lock:
            if p['q'] is q:
                p['q'] = None
                roster()
                t = threading.Timer(GRACE, leave, (key, q))
                t.daemon = True
                t.start()

def fetch(url, data=None, headers={}):
    with urllib.request.urlopen(urllib.request.Request(url, data, headers), timeout=5) as r:
        return r.read().decode(errors='replace')

def public_ip():
    for url in ('https://api.ipify.org', 'https://ifconfig.me/ip', 'https://icanhazip.com'):
        try:
            ip = fetch(url).strip()
            socket.inet_aton(ip)
            return ip
        except (OSError, ValueError):
            pass

def lan_ip():
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
        try:
            s.connect(('8.8.8.8', 80))
            return s.getsockname()[0]
        except OSError:
            return '127.0.0.1'

def find_router(local):
    """UPnP: return (control_url, service_type) or None."""
    ask = ('M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\nMX: 2\r\n'
           'ST: urn:schemas-upnp-org:device:InternetGatewayDevice:1\r\n\r\n')
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.bind((local, 0))
            s.settimeout(3)
            s.sendto(ask.encode(), ('239.255.255.250', 1900))
            while True:
                reply = s.recv(4096).decode(errors='replace')
                loc = re.search(r'(?im)^location:\s*(\S+)', reply)
                if not loc: continue
                for block in re.findall(r'<service>(.*?)</service>', fetch(loc[1]), re.S):
                    kind = re.search(r'<serviceType>(.*?:WAN(?:IP|PPP)Connection:\d)</serviceType>', block)
                    ctl = re.search(r'<controlURL>(.*?)</controlURL>', block)
                    if kind and ctl: return urljoin(loc[1], ctl[1]), kind[1]
    except (OSError, ValueError):
        return None

def soap(router, action, **args):
    url, kind = router
    body = ('<?xml version="1.0"?><s:Envelope xmlns:s="http://schemas.xmlsoap.org/soap/envelope/" '
            's:encodingStyle="http://schemas.xmlsoap.org/soap/encoding/"><s:Body><u:%s xmlns:u="%s">%s</u:%s></s:Body></s:Envelope>'
            % (action, kind, ''.join('<%s>%s</%s>' % (k, v, k) for k, v in args.items()), action))
    return fetch(url, body.encode(), {'Content-Type': 'text/xml', 'SOAPAction': '"%s#%s"' % (kind, action)})

def main():
    global invite
    server = ThreadingHTTPServer(('0.0.0.0', PORT), Handler)
    local, public = lan_ip(), public_ip()
    if public: invite = 'http://%s:%d' % (public, PORT)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    router, opened = find_router(local), False
    if router:
        try:
            soap(router, 'AddPortMapping', NewRemoteHost='', NewExternalPort=PORT, NewProtocol='TCP',
                 NewInternalPort=PORT, NewInternalClient=local, NewEnabled=1,
                 NewPortMappingDescription='Golf85', NewLeaseDuration=0)
            opened = True
            wan = re.search(r'<NewExternalIPAddress>(.*?)<', soap(router, 'GetExternalIPAddress'))
            if wan and public and wan[1] != public:
                print('WARNING: your router address (%s) is not your public IP (%s).\n'
                      'You are behind a second router or CGNAT, so the link below will probably fail.' % (wan[1], public))
        except OSError:
            pass
    print('\nYou play at:        http://localhost:%d' % PORT)
    if public: print('Send your friend:   http://%s:%d' % (public, PORT))
    else: print('Could not detect your public IP.')
    print('Router port opened automatically.' if opened else
          'Could not open the router port. If you have a router, forward TCP %d to %s.' % (PORT, local))
    print('Press Ctrl+C to stop.\n', flush=True)
    if not os.environ.get('NO_BROWSER'):
        webbrowser.open('http://localhost:%d' % PORT)
    try:
        threading.Event().wait()
    except KeyboardInterrupt:
        pass
    finally:
        if opened:
            try: soap(router, 'DeletePortMapping', NewRemoteHost='', NewExternalPort=PORT, NewProtocol='TCP')
            except OSError: pass

if __name__ == '__main__':
    main()
