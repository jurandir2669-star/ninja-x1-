"""RED STRIKE — servidor: contas (login), amigos, salas 4x4, convites e partidas.
Rodar local:  pip install -r requirements.txt  &&  python server.py   ->  http://localhost:8080
Contas: se existir a variável DATABASE_URL (Postgres, ex.: Neon) elas ficam salvas lá pra sempre.
Sem DATABASE_URL elas ficam no arquivo accounts.json (some se o Render reiniciar!).
"""
import asyncio, hashlib, hmac, json, os, random, re, secrets, time
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from aiohttp import web, WSMsgType

ROOT = os.path.dirname(os.path.abspath(__file__))
FILE = os.path.join(ROOT, 'accounts.json')
DB_URL = os.environ.get('DATABASE_URL', '')
ARMAS = {0: (14, 0.07), 1: (34, 0.38)}   # G36C, SL8 -> (dano no corpo, intervalo minimo em s). Cabeca = dano x2
VITORIAS = 3                              # melhor de 5 rounds
USER_RE = re.compile(r'^[A-Za-z0-9_]{3,16}$')
SKINS = {'g36c_padrao', 'g36c_camo', 'g36c_neon', 'g36c_magma', 'g36c_ouro', 'sl8_padrao', 'sl8_camo', 'sl8_magma', 'sl8_neon', 'sl8_ouro',
         'g36c_natal', 'sl8_natal', 'ninja_padrao', 'ninja_natal'}
DEF_EQ = ['g36c_padrao', 'sl8_padrao', 'ninja_padrao']   # [skin G36C, skin SL8, skin do ninja]
# skins que só saem por código (o servidor só aceita se a conta resgatou o código)
CODES = {'natalrs': 'ninja_natal', 'sl8natal': 'sl8_natal', 'g36natal': 'g36c_natal'}
CODE_SKINS = set(CODES.values())
# Contas especiais (nome dourado). Esses nomes ficam reservados: ninguém consegue criar pelo cadastro.
STAFF = {'dudzzx': 'DONO', 'dh_adm': 'ADM', 'dhy_adm': 'ADM', 'gusta_adm': 'ADM', 'vnd_adm': 'ADM'}
STAFF_GRANT = {'dudzzx', 'dhy_adm'}   # ganham 10000 diamantes + 10000 ouro (uma vez só)
role_of = lambda n: STAFF.get(str(n).lower(), '')
players, rooms, dirty = {}, {}, set()


# ------------------------------------------------------------------ armazenamento
class Store:
    def __init__(s):
        s.cache, s.codes, s.pool = {}, {}, None

    async def init(s):
        if DB_URL:
            import asyncpg
            u = urlsplit(DB_URL)   # asyncpg nao aceita channel_binding (vem na URL da Neon)
            q = urlencode([(k, v) for k, v in parse_qsl(u.query) if k != 'channel_binding'])
            s.pool = await asyncpg.create_pool(urlunsplit(u._replace(query=q)), min_size=1, max_size=3, statement_cache_size=0)
            await s.pool.execute('CREATE TABLE IF NOT EXISTS accounts(username text PRIMARY KEY, code text UNIQUE, data jsonb NOT NULL)')
            print('Contas: salvas no Postgres (DATABASE_URL).')
        else:
            if os.path.exists(FILE):
                for u, d in json.load(open(FILE)).items():
                    s.cache[u], s.codes[d['code']] = d, u
            print('AVISO: sem DATABASE_URL, contas salvas só em accounts.json (podem sumir no Render grátis).')

    async def get(s, u):
        u = u.lower()
        if u in s.cache:
            return s.cache[u]
        if s.pool:
            r = await s.pool.fetchrow('SELECT data FROM accounts WHERE username=$1', u)
            if r:
                d = json.loads(r['data'])
                s.cache[u], s.codes[d['code']] = d, u
                return d
        return None

    async def by_code(s, c):
        u = s.codes.get(c)
        if u:
            return await s.get(u)
        if s.pool:
            r = await s.pool.fetchrow('SELECT username FROM accounts WHERE code=$1', c)
            if r:
                return await s.get(r['username'])
        return None

    async def put(s, d):
        u = d['user']
        s.cache[u], s.codes[d['code']] = d, u
        if s.pool:
            await s.pool.execute('INSERT INTO accounts(username,code,data) VALUES($1,$2,$3::jsonb) ON CONFLICT(username) DO UPDATE SET data=$3::jsonb',
                                 u, d['code'], json.dumps(d))
        else:
            tmp = FILE + '.tmp'
            json.dump(s.cache, open(tmp, 'w'))
            os.replace(tmp, FILE)


store = Store()


def clamp(x, hi=10 ** 7):
    try:
        return max(0, min(hi, int(x)))
    except (TypeError, ValueError):
        return 0


def stats_of(a):
    st = a.setdefault('st', {})
    for k in ('pj', 'el', 'rd', 'vi', 'rp', 'rr'):   # partidas, eliminações, red dots, vitórias, rei da partida, rei dos red dot
        st[k] = int(st.get(k, 0))
    return st


def clean_own(o, prev=()):
    o = {x for x in (o if isinstance(o, list) else []) if x in SKINS and (x not in CODE_SKINS or x in prev)}
    return sorted(o | set(DEF_EQ) | {x for x in prev if x in CODE_SKINS})


def clean_eq(e, own):
    e = e if isinstance(e, list) and len(e) >= 2 else DEF_EQ
    e = (list(e) + [DEF_EQ[2]])[:3]
    return [e[i] if e[i] in own and e[i][:1] == 'gsn'[i] else DEF_EQ[i] for i in (0, 1, 2)]


def hpw(pw, salt):
    return hashlib.pbkdf2_hmac('sha256', pw.encode(), bytes.fromhex(salt), 100_000).hex()


async def hash_pw(pw, salt):
    return await asyncio.get_running_loop().run_in_executor(None, hpw, pw, salt)


tokh = lambda t: hashlib.sha256(t.encode()).hexdigest()


async def new_code():
    while True:
        c = ''.join(secrets.choice('ABCDEFGHJKLMNPQRSTUVWXYZ23456789') for _ in range(6))
        if not await store.by_code(c):
            return c


async def names(codes):
    out = []
    for c in codes:
        a = await store.by_code(c)
        if a:
            out.append({'code': c, 'name': a['name'], 'role': role_of(a['user'])})
    return out


def reqs_of(a):
    return [{**r, 'role': role_of(r['name'])} for r in a['reqs']]


async def full_snap(a):
    return {'code': a['code'], 'name': a['name'], 'wallet': a['wallet'], 'own': a['own'], 'eq': a['eq'],
            'role': role_of(a['user']), 'friends': await names(a['friends']), 'reqs': reqs_of(a)}


# ------------------------------------------------------------------ jogador / sala / partida
class P:
    def __init__(s, ws):
        s.ws, s.acc, s.code, s.name, s.role = ws, None, '', '', ''
        s.state, s.room, s.match, s.idx, s.team, s.hp, s.last, s.inv = 'menu', None, None, -1, 0, 100, 0.0, {}

    async def send(s, **m):
        try:
            await s.ws.send_str(json.dumps(m))
        except Exception:
            pass


async def toast(p, m):
    await p.send(t='toast', m=m)


async def push_fl(p):
    await p.send(t='fl', friends=await names(p.acc['friends']), reqs=reqs_of(p.acc))


async def send_invs(p):
    await p.send(t='invs', list=[{'room': k, **v} for k, v in p.inv.items()])


class Room:
    def __init__(s, host):
        s.id, s.slots, s.host, s.match = secrets.token_hex(3).upper(), [None] * 8, host, None
        s.mm = False   # sala criada pelo Play Online (some quando a partida acaba)
        s.slots[0] = host

    def members(s):
        return [p for p in s.slots if p]

    def state(s):
        return {'id': s.id, 'host': s.host.code, 'busy': bool(s.match),
                'slots': [{'code': p.code, 'name': p.name, 'role': p.role} if p else None for p in s.slots]}

    async def push(s):
        st = s.state()
        for p in s.members():
            await p.send(t='room', room=st)


class Match:
    def __init__(s, r):
        s.r, s.pl, s.round, s.phase, s.alive, s.w = r, r.members(), 0, 'wait', True, [0, 0]
        for q in s.pl:
            q.idx = r.slots.index(q)
            q.team = 1 if q.idx < 4 else 2
            q.state, q.match, q.hp = 'match', s, 100
            q.mk = q.mr = 0   # eliminações e red dots (tiro na cabeça) desta partida

    def hps(s):
        h = [0] * 8
        for q in s.pl:
            h[q.idx] = q.hp
        return h

    async def bc(s, skip=None, **m):
        for q in list(s.pl):
            if q is not skip:
                await q.send(**m)

    async def run(s):
        info = [{'idx': q.idx, 'code': q.code, 'name': q.name, 'team': q.team, 'role': q.role} for q in s.pl]
        for q in s.pl:
            await q.send(t='match', players=info, you=q.idx)
        await asyncio.sleep(1)
        await s.round_start()

    async def round_start(s):
        if not s.alive:
            return
        s.round += 1
        s.phase = 'count'
        for q in s.pl:
            q.hp = 100
        await s.bc(t='round', n=s.round, w=s.w)
        await asyncio.sleep(4)
        if s.alive and s.phase == 'count':
            s.phase = 'fight'
            await s.bc(t='go')

    def alive_n(s, team):
        return sum(1 for q in s.pl if q.team == team and q.hp > 0)

    async def check(s):
        if s.phase != 'fight':
            return
        a, b = s.alive_n(1), s.alive_n(2)
        if a and b:
            return
        s.phase = 'over'
        win = 1 if a else 2 if b else 0
        if win:
            s.w[win - 1] += 1
        await s.bc(t='rd', w=win, sc=s.w)
        await asyncio.sleep(6)
        if not s.alive:
            return
        if max(s.w) >= VITORIAS:
            await s.finish(1 if s.w[0] > s.w[1] else 2)
        else:
            await s.round_start()

    async def finish(s, win):
        s.alive = False
        await s.bc(t='end', w=win, sc=s.w)
        await s.award(win)
        s.r.match = None
        for q in s.pl:
            q.match, q.state = None, 'lobby'
        await after_match(s.r)

    async def award(s, win):
        pl = [q for q in s.pl if q.acc]
        if not pl:
            return
        mk, mr = max(q.mk for q in pl), max(q.mr for q in pl)
        for q in pl:
            st = stats_of(q.acc)
            st['pj'] += 1
            st['el'] += q.mk
            st['rd'] += q.mr
            if q.team == win:
                st['vi'] += 1
            if mk > 0 and q.mk == mk:
                st['rp'] += 1
            if mr > 0 and q.mr == mr:
                st['rr'] += 1
            dirty.add(q.acc['user'])

    async def shot(s, p, m):
        if s.phase != 'fight' or p.hp <= 0:
            return
        w = 1 if m.get('w') == 1 else 0
        dano, gap = ARMAS[w]
        now = time.time()
        if now - p.last < gap * 0.6:      # anti-metralhadora
            return
        p.last = now
        h, tg = int(m.get('h', 0)), m.get('tg', -1)
        await s.bc(skip=p, t='shot', i=p.idx, o=m.get('o'), d=m.get('d'), w=w, h=h, tg=tg)
        if h in (1, 2):
            v = next((q for q in s.pl if q.idx == tg), None)
            if v and v.team != p.team and v.hp > 0:
                v.hp = max(0, v.hp - dano * (2 if h == 2 else 1))
                await s.bc(t='hp', h=s.hps(), by=p.idx, tg=v.idx)
                if v.hp <= 0:
                    p.mk += 1
                    p.mr += 1 if h == 2 else 0
                    await s.bc(t='kill', k=p.idx, v=v.idx, rd=h == 2)
                    asyncio.create_task(s.check())


async def match_drop(p):
    s = p.match
    if not s:
        return
    if p in s.pl:
        s.pl.remove(p)
    p.match = None
    if not s.alive:
        return
    t1, t2 = any(q.team == 1 for q in s.pl), any(q.team == 2 for q in s.pl)
    if t1 and t2:
        asyncio.create_task(s.check())
        return
    s.phase, s.alive = 'over', False
    if s.pl:
        await s.bc(t='end', w=1 if t1 else 2, sc=s.w)
        for q in s.pl:
            q.match, q.state = None, 'lobby'
    s.r.match = None
    asyncio.create_task(after_match(s.r))


async def after_match(r):
    if not r.mm:
        return await r.push()
    mem = r.members()
    rooms.pop(r.id, None)
    r.slots = [None] * 8
    for q in mem:
        q.room, q.state = None, 'menu'
        await q.send(t='room', room=None)


# ------------------------------------------------------------------ Play Online (fila)
queue = []
mm_since = 0.0


async def mm_push():
    for q in list(queue):
        await q.send(t='pq', n=len(queue))


async def mm_join(p):
    if p.room or p.match:
        return await toast(p, 'Saia da sala/partida atual primeiro.')
    if p in queue:
        return
    queue.append(p)
    p.state = 'queue'
    await mm_push()


async def mm_leave(p, quiet=False):
    if p not in queue:
        return
    queue.remove(p)
    if p.state == 'queue':
        p.state = 'menu'
    if not quiet:
        await p.send(t='pq', n=0)
    await mm_push()


async def mm_start(g):
    random.shuffle(g)
    n = len(g)
    a = n // 2 + (1 if n % 2 and random.random() < .5 else 0)   # 2 jogadores = 1x1; 3 = 2x1 (lado aleatório)
    r = Room(g[0])
    r.mm = True
    r.slots = [None] * 8
    rooms[r.id] = r
    for i, q in enumerate(g):
        q.room, q.state = r, 'lobby'
        r.slots[i if i < a else 4 + i - a] = q
    r.match = Match(r)
    asyncio.create_task(r.match.run())


async def mm_tick():
    global mm_since
    if len(queue) < 2:
        mm_since = 0.0
        return
    now = time.time()
    mm_since = mm_since or now
    if len(queue) >= 8 or now - mm_since >= 5:   # espera 5s pra mais gente entrar
        g = queue[:8]
        del queue[:len(g)]
        mm_since = 0.0
        await mm_push()
        await mm_start(g)


async def room_new(p):
    await mm_leave(p, True)
    if p.room:
        return await p.room.push()
    r = Room(p)
    rooms[r.id], p.room, p.state = r, r, 'lobby'
    await r.push()


async def room_leave(p):
    r = p.room
    if not r:
        return
    if p.match:
        await match_drop(p)
    p.room, p.state = None, 'menu'
    if p in r.slots:
        r.slots[r.slots.index(p)] = None
    await p.send(t='room', room=None)
    mem = r.members()
    if not mem:
        rooms.pop(r.id, None)
        for q in list(players.values()):
            if r.id in q.inv:
                del q.inv[r.id]
                await send_invs(q)
    else:
        if r.host is p:
            r.host = mem[0]
        await r.push()


async def room_invite(p, to):
    r = p.room
    if not r or r.match:
        return await toast(p, 'Entre numa sala primeiro.')
    if None not in r.slots:
        return await toast(p, 'A sala está cheia.')
    q = players.get(to)
    if to not in p.acc['friends'] or not q or q.state == 'match':
        return await toast(p, 'Seu amigo está offline ou em partida.')
    if q.room is r:
        return
    q.inv[r.id] = {'from': p.code, 'name': p.name, 'role': p.role}
    await send_invs(q)
    await toast(q, p.name + ' te convidou para uma sala!')
    await toast(p, 'Convite enviado!')


async def room_accept(p, rid):
    await mm_leave(p, True)
    r = rooms.get(rid)
    p.inv.pop(rid, None)
    if not r or r.match or None not in r.slots or p.state == 'match':
        await send_invs(p)
        return await toast(p, 'Essa sala não está mais disponível.')
    if p.room and p.room is not r:
        await room_leave(p)
    cnt = [sum(1 for q in r.slots[:4] if q), sum(1 for q in r.slots[4:] if q)]
    order = list(range(8)) if cnt[0] <= cnt[1] else list(range(4, 8)) + list(range(4))
    slot = next(i for i in order if r.slots[i] is None)
    r.slots[slot], p.room, p.state = p, r, 'lobby'
    await send_invs(p)
    await r.push()


async def room_start(p):
    r = p.room
    if not r or r.host is not p or r.match:
        return
    if not any(r.slots[:4]) or not any(r.slots[4:]):
        return await toast(p, 'Precisa de pelo menos 1 jogador em cada equipe.')
    r.match = Match(r)
    asyncio.create_task(r.match.run())


async def leave_all(p):
    await mm_leave(p, True)
    await room_leave(p)
    if p.code and players.get(p.code) is p:
        del players[p.code]


# ------------------------------------------------------------------ amigos
async def f_request(p, to):
    me, tgt = p.acc, await store.by_code(str(to)[:8].upper())
    if not tgt or tgt['code'] == me['code']:
        return await toast(p, 'ID não encontrado.')
    if tgt['code'] in me['friends']:
        return await toast(p, 'Esse jogador já é seu amigo.')
    if any(r['code'] == tgt['code'] for r in me['reqs']):
        return await f_accept(p, tgt['code'])
    if any(r['code'] == me['code'] for r in tgt['reqs']):
        return await toast(p, 'Pedido já enviado.')
    tgt['reqs'].append({'code': me['code'], 'name': me['name']})
    await store.put(tgt)
    q = players.get(tgt['code'])
    if q:
        await push_fl(q)
        await toast(q, me['name'] + ' quer ser seu amigo!')
    await toast(p, 'Pedido enviado!')


async def f_accept(p, code):
    me, other = p.acc, await store.by_code(code)
    if not other:
        return
    me['reqs'] = [r for r in me['reqs'] if r['code'] != code]
    for a, b in ((me, other), (other, me)):
        if b['code'] not in a['friends']:
            a['friends'].append(b['code'])
    await store.put(me)
    await store.put(other)
    for a in (me, other):
        q = players.get(a['code'])
        if q:
            await push_fl(q)


async def f_decline(p, code):
    p.acc['reqs'] = [r for r in p.acc['reqs'] if r['code'] != code]
    await store.put(p.acc)
    await push_fl(p)


async def f_remove(p, code):
    me, other = p.acc, await store.by_code(code)
    me['friends'] = [c for c in me['friends'] if c != code]
    await store.put(me)
    await push_fl(p)
    if other:
        other['friends'] = [c for c in other['friends'] if c != me['code']]
        await store.put(other)
        q = players.get(code)
        if q:
            await push_fl(q)


# ------------------------------------------------------------------ login
async def auth_err(p, e, tok=0):
    await p.send(t='auth', ok=False, err=e, tok=tok)


async def login_ok(p, a, tok):
    old = players.get(a['code'])
    if old and old is not p:
        await leave_all(old)
        try:
            await old.ws.close()
        except Exception:
            pass
    p.acc, p.code, p.name, p.role = a, a['code'], a['name'], role_of(a['user'])
    players[p.code] = p
    await p.send(t='auth', ok=True, user=a['user'], token=tok, acc=await full_snap(a), persist=bool(store.pool))


async def do_auth(p, m):
    t, user = m['t'], str(m.get('user', '')).strip()
    if t == 'tok':
        a = await store.get(user) if USER_RE.match(user) else None
        if a and tokh(str(m.get('tok', ''))) in a['tokens']:
            return await login_ok(p, a, None)
        return await auth_err(p, 'Sessão expirada. Entre de novo.', 1)
    pw = str(m.get('pw', ''))
    if not USER_RE.match(user) or not 4 <= len(pw) <= 64:
        return await auth_err(p, 'Usuário: 3 a 16 letras ou números. Senha: mínimo 4.')
    await asyncio.sleep(0.3)   # atrapalha tentativas em massa
    a = await store.get(user)
    if t == 'reg':
        if a:
            return await auth_err(p, 'Esse usuário já existe.')
        if user.lower() in STAFF:
            return await auth_err(p, 'Esse nome é reservado.')
        salt, ini = secrets.token_hex(8), m.get('init') if isinstance(m.get('init'), dict) else {}
        own = clean_own(ini.get('own'))
        a = {'user': user.lower(), 'name': user, 'code': await new_code(), 'salt': salt, 'hash': await hash_pw(pw, salt), 'tokens': [],
             'friends': [], 'reqs': [], 'created': time.time(), 'own': own, 'eq': clean_eq(ini.get('eq'), own),
             'wallet': {'d': clamp(ini.get('d', 1500), 100000), 'c': clamp(ini.get('c', 0), 10 ** 6)}}
    elif not a or not hmac.compare_digest(await hash_pw(pw, a['salt']), a['hash']):
        return await auth_err(p, 'Usuário ou senha incorretos.')
    tok = secrets.token_hex(16)
    a['tokens'] = (a['tokens'] + [tokh(tok)])[-5:]
    await store.put(a)
    await login_ok(p, a, tok)


async def seed_staff():
    """Cria/atualiza as contas especiais. Senhas: variável STAFF_PASSWORDS no Render, ex.:
    STAFF_PASSWORDS=dudzzx=SENHA1;dh_adm=SENHA2;dhy_adm=SENHA5;gusta_adm=SENHA3;vnd_adm=SENHA4
    Sem a variável, a conta é criada com uma senha aleatória que aparece UMA vez no log."""
    env = {}
    for part in os.environ.get('STAFF_PASSWORDS', '').split(';'):
        if '=' in part:
            u, pw = part.split('=', 1)
            env[u.strip().lower()] = pw.strip()
    for u, tag in STAFF.items():
        a, pw = await store.get(u), env.get(u)
        if pw and not 4 <= len(pw) <= 64:
            print(f'STAFF_PASSWORDS: a senha de {u} precisa ter de 4 a 64 caracteres (ignorada).')
            pw = None
        if not a:
            gerada = not pw
            pw = pw or secrets.token_urlsafe(9)
            salt = secrets.token_hex(8)
            a = {'user': u, 'name': u, 'code': await new_code(), 'salt': salt, 'hash': await hash_pw(pw, salt), 'tokens': [],
                 'friends': [], 'reqs': [], 'created': time.time(), 'own': clean_own([]), 'eq': list(DEF_EQ), 'wallet': {'d': 1500, 'c': 0}}
            await store.put(a)
            print(f'Conta {tag} criada: {u}' + (f'  senha gerada: {pw}  (anote!)' if gerada else ''))
        elif pw and not hmac.compare_digest(await hash_pw(pw, a['salt']), a['hash']):
            a['salt'] = secrets.token_hex(8)
            a['hash'], a['tokens'] = await hash_pw(pw, a['salt']), []
            await store.put(a)
            print(f'Senha de {u} atualizada.')
        a = await store.get(u)
        if u in STAFF_GRANT and a and not a.get('grant'):
            a['wallet'] = {'d': max(a['wallet']['d'], 10000), 'c': max(a['wallet']['c'], 10000)}
            a['grant'] = 1
            await store.put(a)
            print(f'{u}: 10000 diamantes e 10000 ouro entregues.')


async def handle(p, m):
    t = m.get('t')
    a = p.acc
    if t == 'rc':
        await room_new(p)
    elif t == 'ri':
        await room_invite(p, str(m.get('to', '')))
    elif t == 'ra':
        await room_accept(p, str(m.get('room', '')))
    elif t == 'rx':
        p.inv.pop(str(m.get('room', '')), None)
        await send_invs(p)
    elif t == 'rm':
        r, sl = p.room, m.get('slot')
        if r and not r.match and isinstance(sl, int) and 0 <= sl < 8 and r.slots[sl] is None:
            r.slots[r.slots.index(p)] = None
            r.slots[sl] = p
            await r.push()
    elif t in ('rl', 'lv'):
        await room_leave(p)
    elif t == 'rs':
        await room_start(p)
    elif t == 'fq':
        await f_request(p, m.get('to', ''))
    elif t == 'fa':
        await f_accept(p, str(m.get('to', '')))
    elif t == 'fd':
        await f_decline(p, str(m.get('to', '')))
    elif t == 'fr':
        await f_remove(p, str(m.get('to', '')))
    elif t == 'pq':
        await mm_join(p)
    elif t == 'pc':
        await mm_leave(p)
    elif t == 'pf':
        x = await store.by_code(str(m.get('to', ''))[:8].upper())
        if x and (x['code'] == a['code'] or x['code'] in a['friends']):
            await p.send(t='pf', code=x['code'], name=x['name'], role=role_of(x['user']), st=stats_of(x))
    elif t == 'cd':
        sk = CODES.get(str(m.get('c', '')).strip().lower())
        p.cf = getattr(p, 'cf', 0)
        if p.cf >= 10:
            await toast(p, 'Muitas tentativas erradas. Tente de novo mais tarde.')
        elif not sk:
            p.cf += 1
            await toast(p, 'Código inválido.')
        elif sk in a['own']:
            await toast(p, 'Você já resgatou esse código.')
        else:
            a['own'] = sorted(set(a['own']) | {sk})
            dirty.add(a['user'])
            await p.send(t='cdok', sk=sk)
    elif t == 'gf':   # presente de diamantes: só o DONO
        if role_of(a['user']) != 'DONO':
            return
        try:
            n = int(m.get('n', 0))
        except (TypeError, ValueError):
            return
        x = await store.by_code(str(m.get('to', '')).strip().upper()[:8])
        if n not in (100, 500, 1000, 5000):
            return
        if not x:
            return await toast(p, 'ID não encontrado.')
        x['wallet']['d'] = clamp(x['wallet']['d'] + n)
        dirty.add(x['user'])
        q = players.get(x['code'])
        if q:
            await q.send(t='gift', n=n, by=a['name'])
        await toast(p, f'Presente de {n} diamantes enviado para {x["name"]}!')
    elif t == 'sv':
        a['wallet'] = {'d': clamp(m.get('d')), 'c': clamp(m.get('c'))}
        a['own'] = clean_own(m.get('own'), a['own'])
        a['eq'] = clean_eq(m.get('eq'), a['own'])
        dirty.add(a['user'])
    elif t == 'out':
        a['tokens'] = [x for x in a['tokens'] if x != tokh(str(m.get('tok', '')))]
        await store.put(a)
    elif t == 'st' and p.match:
        await p.match.bc(skip=p, **{**m, 'i': p.idx})
    elif t == 'sh' and p.match:
        await p.match.shot(p, m)


async def ws_handler(req):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=2 ** 16)
    await ws.prepare(req)
    p = P(ws)
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                m = json.loads(msg.data)
                if not isinstance(m, dict):
                    continue
            except ValueError:
                continue
            if m.get('t') in ('reg', 'log', 'tok'):
                await do_auth(p, m)
            elif p.acc:
                await handle(p, m)
    finally:
        if p.acc:
            await leave_all(p)
    return ws


async def loops():
    n = 0
    while True:
        await asyncio.sleep(1)
        n += 1
        await mm_tick()
        if n % 2 == 0:
            for p in list(players.values()):
                fs = {c: [players[c].name, players[c].state] for c in p.acc['friends'] if c in players}
                await p.send(t='fs', f=fs)
        if n % 3 == 0 and dirty:
            for u in list(dirty):
                dirty.discard(u)
                if u in store.cache:
                    await store.put(store.cache[u])


@web.middleware
async def cors(req, handler):
    r = await handler(req)
    r.headers['Access-Control-Allow-Origin'] = '*'
    return r


async def index(_):
    return web.FileResponse(os.path.join(ROOT, 'index.html'))


async def ping(_):
    return web.Response(text='ok')


async def asset(req):
    # aceita os arquivos tanto na pasta assets/ quanto soltos ao lado do server.py (facilita subir pelo celular)
    n = os.path.basename(req.match_info['n'])
    for d in (os.path.join(ROOT, 'assets'), ROOT):
        f = os.path.join(d, n)
        if os.path.isfile(f) and n not in ('server.py', 'accounts.json'):
            return web.FileResponse(f)
    raise web.HTTPNotFound()


async def start_bg(app):
    await store.init()
    await seed_staff()
    app['bg'] = asyncio.create_task(loops())


app = web.Application(middlewares=[cors])
app.add_routes([web.get('/', index), web.get('/ping', ping), web.get('/ws', ws_handler), web.get('/assets/{n}', asset)])
app.on_startup.append(start_bg)

if __name__ == '__main__':
    web.run_app(app, host='0.0.0.0', port=int(os.environ.get('PORT', 8080)))
