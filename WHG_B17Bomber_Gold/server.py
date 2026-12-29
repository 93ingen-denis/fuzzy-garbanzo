#!/usr/bin/env python3
"""Iron Meridian co-op server (up to 3 players). Run: python3 server.py [port]   (standard library only)"""
import collections, hmac, json, os, re, secrets, select, socket, sys, threading, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urljoin

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
GRACE = float(os.environ.get('GRACE', 180))
PASSWORD = '1969'    # your friends type this to get in; change it here if you like
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'index.html')
ROLES = ('host', 'p2', 'p3')
cond = threading.Condition()
seats = {}      # role -> that player's mailbox
invite = None
lan = None
sessions = set()                   # one token for each correct password entry
wrong = collections.Counter()      # wrong tries per address

LOGIN = '''<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Password</title>
<style>body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#14181a;color:#e8e6dc;font-family:monospace}
form{padding:24px;border:1px solid #3a4044;text-align:center;max-width:90vw}
input,button{font:inherit;font-size:20px;padding:10px 14px;margin:6px}
input{background:#0b0e10;color:#e8e6dc;border:1px solid #3a4044;width:9em}
button{background:#e2a93b;color:#14181a;border:0;cursor:pointer}p{color:#e2a93b}</style>
<form method="post" action="/login"><h1>Password</h1>
<input type="password" name="password" aria-label="Password" autofocus required autocomplete="off"><button>Enter</button>
<p role="alert">%s</p></form></html>'''

def login(ip, password):
    """Return (token, '') or (None, reason). Guessing is cut off until the server restarts."""
    with cond:
        if wrong[ip] >= 5 or sum(wrong.values()) >= 20:
            return None, 'Too many wrong tries. The host must restart the server.'
        if not hmac.compare_digest(password.encode(), PASSWORD.encode()):
            wrong[ip] += 1
            print('Wrong password from %s' % ip, flush=True)
            return None, 'Wrong password.'
        token = secrets.token_hex(16)
        sessions.add(token)
        return token, ''

def put(seat, m):                      # call with cond held
    seat['n'] += 1
    seat['log'].append((seat['n'], m))
    cond.notify_all()

def drop(role):                        # call with cond held
    del seats[role]
    for s in seats.values(): put(s, {'t': 'peer', 'on': False, 'role': role})
    cond.notify_all()
    print('The %s left' % role, flush=True)

def expire(role, seat, conn):
    with cond:
        if seats.get(role) is seat and seat['conn'] is conn and not seat['live']: drop(role)

class Handler(BaseHTTPRequestHandler):
    protocol_version = 'HTTP/1.1'      # keep the connection open between moves
    disable_nagle_algorithm = True     # send small packets at once
    def log_message(self, *a): pass

    def local(self):
        # the host is whoever plays on this PC; only they may run the battle
        name = self.headers.get('Host', '').rsplit(':', 1)[0]
        return self.client_address[0].startswith('127.') and name in ('127.0.0.1', 'localhost')

    def reply(self, body=b'', kind='text/plain', code=200):
        self.send_response(code)
        self.send_header('Content-Type', kind)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        self.wfile.write(body)

    def allowed(self):
        if self.local(): return True
        for part in self.headers.get('Cookie', '').split(';'):
            name, _, value = part.strip().partition('=')
            if name == 'meridian' and value in sessions: return True
        return False

    def ask_password(self, note=''):
        self.reply((LOGIN % note).encode(), 'text/html; charset=utf-8')

    def do_GET(self):
        url = urlparse(self.path)
        if not self.allowed():
            # nothing is served to a remote player until the password is right
            if url.path in ('/events', '/info'): return self.reply(code=403)
            return self.ask_password()
        if url.path == '/events':
            q = parse_qs(url.query)
            role, key = q.get('role', ['guest'])[0], q.get('k', [''])[0]
            if role not in ('host', 'guest') or not key or (role == 'host' and not self.local()):
                return self.reply(code=403)
            return self.events(role, key)
        if url.path == '/info':
            return self.reply(json.dumps({'url': invite, 'lan': lan, 'local': self.local()}).encode(), 'application/json')
        with open(PAGE, 'rb') as f: self.reply(f.read(), 'text/html; charset=utf-8')

    def do_POST(self):
        url = urlparse(self.path)
        q = parse_qs(url.query)
        try:
            size = int(self.headers.get('Content-Length', 0))
            if not 0 <= size <= 200000:
                self.close_connection = True
                return self.reply(code=413)
            body = self.rfile.read(size)
            if url.path == '/login':
                typed = parse_qs(body.decode(errors='replace')).get('password', [''])[0]
                token, note = login(self.client_address[0], typed)
                if not token: return self.ask_password(note)
                self.send_response(303)
                self.send_header('Location', '/')
                self.send_header('Set-Cookie', 'meridian=%s; Path=/; HttpOnly; SameSite=Strict' % token)
                self.send_header('Content-Length', '0')
                return self.end_headers()
            if not self.allowed():
                return self.reply(code=403)
            key = q.get('k', [''])[0]
            with cond:
                role = next((r for r, s in seats.items() if s['key'] == key), None)
                if role and url.path == '/bye':
                    drop(role)
                elif role and url.path == '/send':
                    n = int(q['n'][0])
                    if n > seats[role]['got']:          # ignore a repeated batch
                        seats[role]['got'] = n
                        hosting = role == 'host'
                        kinds = ('go', 'st', 'say', 'end') if hosting else ('hit', 'drop')
                        targets = [s for r, s in seats.items() if (r != 'host' if hosting else r == 'host')]
                        for m in json.loads(body):
                            if m['t'] in kinds:
                                m['from'] = role
                                for s in targets: put(s, m)
        except (ValueError, KeyError, TypeError):
            pass
        self.reply()

    def events(self, role, key):
        conn = object()
        self.send_response(200)
        self.send_header('Content-Type', 'text/event-stream')
        self.send_header('Cache-Control', 'no-cache, no-transform')
        self.send_header('Connection', 'close')
        self.end_headers()
        with cond:
            if role == 'guest':        # same key gets the same job back, else first free job
                role = next((r for r in ROLES[1:] if r in seats and seats[r]['key'] == key), None) \
                    or next((r for r in ROLES[1:] if r not in seats), None) \
                    or next((r for r in ROLES[1:] if not seats[r]['live']), 'p2')
            seat = seats.get(role)
            if seat and seat['key'] != key and seat['live']:
                seat = None
            elif not seat or seat['key'] != key:
                seat = seats[role] = {'key': key, 'log': collections.deque(maxlen=1500), 'n': 0, 'got': 0}
                put(seat, {'t': 'hello', 'role': role})
                for r, s in seats.items():
                    if r != role:
                        put(s, {'t': 'peer', 'on': True, 'role': role})
                        put(seat, {'t': 'peer', 'on': True, 'role': r})
                print('The %s connected from %s' % (role, self.client_address[0]), flush=True)
            if seat:
                seat['conn'], seat['live'] = conn, True
                cond.notify_all()
        if not seat:
            self.wfile.write(b'data: {"t": "full"}\n\n')
            return
        last = self.headers.get('Last-Event-ID', '')
        sent, idle = int(last) if last.isdigit() else 0, 0
        if sent > seat['n']: sent = 0  # the seat was recreated while this player was away
        try:
            while True:
                with cond:
                    if seats.get(role) is not seat or seat['conn'] is not conn: break
                    if seat['n'] <= sent: cond.wait(1)
                    batch = [(n, m) for n, m in seat['log'] if n > sent]
                if batch:
                    self.wfile.write(''.join('id: %d\ndata: %s\n\n' % (n, json.dumps(m)) for n, m in batch).encode())
                    sent, idle = batch[-1][0], 0
                else:
                    idle += 1
                    if idle >= 10:
                        self.wfile.write(b': ping\n\n')
                        idle = 0
                if select.select([self.connection], [], [], 0)[0] and not self.connection.recv(1, socket.MSG_PEEK):
                    break
        except OSError:
            pass
        with cond:
            if seats.get(role) is seat and seat['conn'] is conn:
                seat['live'] = False
                t = threading.Timer(GRACE, expire, (role, seat, conn))
                t.daemon = True
                t.start()

class Server(ThreadingHTTPServer):
    allow_reuse_address = os.name != 'nt'   # on Windows this would let two servers share a port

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
    global invite, lan
    try:
        server = Server(('0.0.0.0', PORT), Handler)
    except OSError:
        print('Port %d is already in use. Close the other server window, or run: py server.py %d' % (PORT, PORT + 1))
        return
    local, public = lan_ip(), public_ip()
    if public: invite = 'http://%s:%d' % (public, PORT)
    lan = 'http://%s:%d' % (local, PORT)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    router, opened = find_router(local), False
    if router:
        try:
            soap(router, 'AddPortMapping', NewRemoteHost='', NewExternalPort=PORT, NewProtocol='TCP',
                 NewInternalPort=PORT, NewInternalClient=local, NewEnabled=1,
                 NewPortMappingDescription='Iron Meridian', NewLeaseDuration=0)
            opened = True
            wan = re.search(r'<NewExternalIPAddress>(.*?)<', soap(router, 'GetExternalIPAddress'))
            if wan and public and wan[1] != public:
                print('WARNING: your router address (%s) is not your public IP (%s).\n'
                      'You are behind a second router or CGNAT, so the link below will probably fail.' % (wan[1], public))
        except OSError:
            pass
    print('\nYou play at:        http://127.0.0.1:%d' % PORT)
    if public: print('Send your friends:  http://%s:%d' % (public, PORT))
    else: print('Could not detect your public IP.')
    print('Same home network:  http://%s:%d' % (local, PORT))
    print('Router port opened automatically.' if opened else
          'Could not open the router port. If you have a router, forward TCP %d to %s.' % (PORT, local))
    print('Friend password:    %s' % PASSWORD)
    print('Press Ctrl+C to stop.\n', flush=True)
    if not os.environ.get('NO_BROWSER'):
        webbrowser.open('http://127.0.0.1:%d' % PORT)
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
