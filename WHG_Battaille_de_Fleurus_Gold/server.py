#!/usr/bin/env python3
"""Bataille de Fleurus 1v1 server. Run: python3 server.py [port]   (standard library only)"""
import hashlib, hmac, json, os, queue, re, select, socket, sys, threading, time, urllib.request, webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs, urljoin

PORT = int(sys.argv[1]) if len(sys.argv) > 1 else 3000
GRACE = float(os.environ.get('GRACE', 30))
PASSWORD = os.environ.get('PASSWORD', '1969')
TOKEN = hashlib.sha256(('fleurus:' + PASSWORD).encode()).hexdigest()
LOGIN = '''<!doctype html><html><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>YOU SHALL NOT PASS</title><style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0b1d3a;font-family:Georgia,serif;color:#f3e6bd}
form{background:#16294d;padding:28px 30px;border-radius:12px;text-align:center;box-shadow:0 10px 40px #000a;max-width:86vw}
h1{margin:0 0 14px;font-size:26px;color:#ffd54a}input,button{font:inherit;font-size:18px;padding:11px 14px;border-radius:6px;border:0;margin:6px 0;width:100%;box-sizing:border-box}
button{background:#d4a82f;color:#222;font-weight:bold;cursor:pointer}p{color:#ff8a80;min-height:20px;margin:6px 0 0}
</style></head><body><form method="post" action="/login"><h1>Bataille de Fleurus</h1>
<input type="password" name="password" placeholder="Password" autofocus autocomplete="current-password"><button>Enter</button><p>MSG</p></form></body></html>'''
PAGE = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'index.html')
lock = threading.RLock()
players, history, seq, next_id = {}, [], 0, 1
invite = None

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

COUNT = {10: 1, 9: 1, 8: 2, 7: 3, 6: 4, 5: 4, 4: 4, 3: 5, 2: 8, 1: 1, 11: 6, 0: 1}
LAKE = {(r, c) for r in (4, 5) for c in (2, 3, 6, 7)}
G = {}

def reset_game():
    G.clear()
    G.update(side={}, board={}, ready=set(), turn=0, over=False, go=False)

reset_game()

def side_of(pid):
    live = sorted((p for p in players.values() if p['q']), key=lambda p: (not p['local'], p['id']))
    ids = [p['id'] for p in live]
    return ids.index(pid) if pid in ids and ids.index(pid) < 2 else None

def legal(s, fr, fc, tr, tc):
    b = G['board']
    p = b.get((fr, fc))
    if not p or p[0] != s or p[1] in (0, 11): return False
    if not (0 <= tr < 10 and 0 <= tc < 10) or (tr, tc) in LAKE: return False
    dr, dc = tr - fr, tc - fc
    if (dr != 0) == (dc != 0): return False
    n = abs(dr) + abs(dc)
    if n > 1 and p[1] != 2: return False
    sr, sc = (dr > 0) - (dr < 0), (dc > 0) - (dc < 0)
    for k in range(1, n):
        q = (fr + sr * k, fc + sc * k)
        if q in b or q in LAKE: return False
    t = b.get((tr, tc))
    return not t or t[0] != s

def can_move(s):
    b = G['board']
    for (r, c), p in b.items():
        if p[0] != s or p[1] in (0, 11): continue
        for dr, dc in ((1, 0), (-1, 0), (0, 1), (0, -1)):
            y, x = r + dr, c + dc
            if 0 <= y < 10 and 0 <= x < 10 and (y, x) not in LAKE and (b.get((y, x)) is None or b[(y, x)][0] != s):
                return True
    return False

def handle(m):
    """Referee: the server keeps every army secret and only reveals ranks when pieces fight."""
    t, pid = m.get('t'), m.get('id')
    if t == 'start':
        reset_game()
        event({'t': 'start'})
    elif t == 'setup':
        s = G['side'].get(pid)
        if s is None: s = side_of(pid)
        p = m.get('p')
        if (s is None or s in G['ready'] or s in G['side'].values() and G['side'].get(pid) != s
                or not isinstance(p, list) or len(p) != 40 or any(type(x) is not int for x in p)
                or any(p.count(k) != v for k, v in COUNT.items())):
            return
        for i, rank in enumerate(p):
            r, c = 6 + i // 10, i % 10
            if s == 1: r, c = 9 - r, 9 - c
            G['board'][(r, c)] = [s, rank]
        G['side'][pid] = s
        G['ready'].add(s)
        event({'t': 'ready', 'side': s})
        if len(G['ready']) == 2:
            G['go'] = True
            event({'t': 'go', 'sides': {str(k): v for k, v in G['side'].items()}})
    elif t == 'move':
        s = G['side'].get(pid)
        try:
            fr, fc, tr, tc = [int(m[k]) for k in ('fr', 'fc', 'tr', 'tc')]
        except (KeyError, TypeError, ValueError):
            return event({'t': 'bad', 'id': pid})
        if s == 1: fr, fc, tr, tc = 9 - fr, 9 - fc, 9 - tr, 9 - tc
        if not G['go'] or G['over'] or s is None or s != G['turn'] or not legal(s, fr, fc, tr, tc):
            return event({'t': 'bad', 'id': pid})
        b = G['board']
        a = b.pop((fr, fc))
        d = b.get((tr, tc))
        ev, win = {'t': 'move', 'f': [fr, fc], 'to': [tr, tc]}, None
        if d:
            ra, rd = a[1], d[1]
            ev['a'], ev['d'] = ra, rd
            if rd == 0: b[(tr, tc)], win = a, s
            elif rd == 11:
                if ra == 3: b[(tr, tc)] = a
            elif ra == 1 and rd == 10 or ra > rd: b[(tr, tc)] = a
            elif ra == rd: del b[(tr, tc)]
        else:
            b[(tr, tc)] = a
        G['turn'] = 1 - s
        if win is None and not can_move(1 - s): win = s
        ev['turn'] = G['turn']
        if win is not None:
            G['over'] = True
            ev['win'] = win
            ev['rv'] = [[r, c, v[0], v[1]] for (r, c), v in b.items()]
        event(ev)

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a): pass

    def authorized(self):
        # a cookie given at the password page; no user name is involved
        for part in self.headers.get('Cookie', '').split(';'):
            k, _, v = part.strip().partition('=')
            if k == 'fleurus' and hmac.compare_digest(v, TOKEN): return True
        return False

    def deny(self):
        self.send_response(401)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def page(self, text, code=200, extra=()):
        data = text.encode()
        self.send_response(code)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        for h in extra: self.send_header(*h)
        self.end_headers()
        self.wfile.write(data)

    def login(self):
        size = int(self.headers.get('Content-Length', 0) or 0)
        pw = parse_qs(self.rfile.read(size).decode('utf-8', 'replace') if 0 < size <= 1000 else '').get('password', [''])[0]
        if hmac.compare_digest(pw.encode(), PASSWORD.encode()):
            self.send_response(303)
            self.send_header('Location', '/')
            self.send_header('Set-Cookie', 'fleurus=%s; Path=/; HttpOnly; SameSite=Lax; Max-Age=2592000' % TOKEN)
            self.send_header('Content-Length', '0')
            self.end_headers()
        else:
            time.sleep(1)  # slow down guessing
            self.page(LOGIN.replace('MSG', 'Wrong password'))

    def do_GET(self):
        url = urlparse(self.path)
        if not self.authorized():
            return self.page(LOGIN.replace('MSG', '')) if url.path in ('/', '/index.html') else self.deny()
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
        if urlparse(self.path).path == '/login': return self.login()
        if not self.authorized(): return self.deny()
        try:
            size = int(self.headers.get('Content-Length', 0))
            if 0 < size <= 10000:
                m = json.loads(self.rfile.read(size))
                if m['t'] in ('start', 'setup', 'move'):
                    with lock: handle(m)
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
                 NewPortMappingDescription='Fleurus', NewLeaseDuration=0)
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
    print('Password to enter the game: %s' % PASSWORD)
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
