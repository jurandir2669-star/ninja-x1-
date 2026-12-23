"""RED STRIKE — servidor: contas (login), amigos, salas 4x4, convites e partidas.
Rodar local:  pip install -r requirements.txt  &&  python server.py   ->  http://localhost:8080
Contas: se existir a variável DATABASE_URL (Postgres, ex.: Neon) elas ficam salvas lá pra sempre.
Sem DATABASE_URL elas ficam no arquivo accounts.json (some se o Render reiniciar!).
"""
import asyncio, hashlib, hmac, json, mimetypes, os, re, secrets, time, traceback
from urllib.parse import urlsplit, urlunsplit, parse_qsl, urlencode
from aiohttp import web, WSMsgType

mimetypes.add_type('image/webp', '.webp')
ROOT = os.path.dirname(os.path.abspath(__file__))
FILE = os.path.join(ROOT, 'accounts.json')
DB_URL = os.environ.get('DATABASE_URL', '')
ARMAS = {0: (14, 0.07), 1: (34, 0.38)}   # G36C, SL8 -> (dano no corpo, intervalo minimo em s). Cabeca = dano x2
VITORIAS = 4                              # até 6 rounds; 3x3 vai pro 7º
IMUNE = 1.0                               # segundos de imunidade (todo mundo) assim que o round começa ("JÁ!")
USER_RE = re.compile(r'^[A-Za-z0-9_]{3,16}$')
# v14: armas novas. Cada arma tem um slot (0 = principal, 1 = secundária) e (dano no corpo, intervalo mínimo em s).
# G36C, UMP-45 e Benelli M4 ocupam o slot 0; SL8 e FX9D o slot 1. Cabeça = dano x2.
WSLOT = {'g36c': 0, 'ump45': 0, 'bnl': 0, 'sl8': 1, 'fx9d': 1}
WSTAT = {'g36c': (14, 0.07), 'ump45': (11, 0.05), 'bnl': (46, 0.5), 'sl8': (34, 0.38), 'fx9d': (20, 0.12)}
SKINS = {'g36c_padrao', 'g36c_camo', 'g36c_neon', 'g36c_magma', 'g36c_ouro', 'sl8_padrao', 'sl8_camo', 'sl8_magma', 'sl8_neon', 'sl8_ouro'}
for _w in ('ump45', 'bnl', 'fx9d'):
    for _k in ('padrao', 'camo', 'neon', 'magma', 'ouro', 'sangue'):
        SKINS.add(_w + '_' + _k)
SKINS.update({'g36c_natal', 'sl8_natal'})   # skins de Natal: só por código
DEF_EQ = ['g36c_padrao', 'sl8_padrao']
DEF_OWN = {'g36c_padrao', 'sl8_padrao', 'ump45_padrao', 'bnl_padrao', 'fx9d_padrao'}   # armas padrão: todo mundo já tem
wtype = lambda sid: str(sid).split('_')[0]
# Contas especiais (nome dourado). Esses nomes ficam reservados: ninguém consegue criar pelo cadastro.
STAFF = {'dudzzx': 'DONO', 'dh_adm': 'ADM', 'gusta_adm': 'ADM', 'vnd_adm': 'ADM', 'the_adm_dh': 'ADM', 'gustav_012': 'ADM'}
VFU = set()                               # contas com selo de verificado (aceitaram o convite do desenvolvedor)
role_of = lambda n: STAFF.get(str(n).lower(), '') or ('VF' if str(n).lower() in VFU else '')
players, rooms, dirty = {}, {}, set()

# v11: contas especiais. Todas nascem/ficam com o verificado e a patente máxima (Imortal II).
# inf = saldo infinito (d = diamantes, c = ouro). ck = menu cheat na gameplay.
# As senhas podem ser trocadas pelas variáveis ADM_DH_PW e CEO_FULL_PW no Render.
INF_V, RP_MAX = 9_999_999, 1100           # 1100 pontos = patente 22 (Imortal II)
SPECIAL = {
    'the_adm_dh': {'pw': os.environ.get('ADM_DH_PW', '050514'), 'inf': {'d': 1, 'c': 1}, 'ck': 0},
    'ceo_full': {'pw': os.environ.get('CEO_FULL_PW', 'ceovip09'), 'inf': {'d': 1}, 'ck': 0},   # ck 0 = sem painel cheat
    'gustav_012': {'name': 'Gustav_012', 'pw': os.environ.get('GUSTAV_PW', '123gustavo4'), 'inf': {'d': 1, 'c': 1}, 'ck': 0},
}


def pin_inf(a):
    for k in a.get('inf') or {}:
        a['wallet'][k] = INF_V

# Conta presenteada pelo desenvolvedor. Ela nasce SEM o verificado: tem uma mensagem em "Atualização"
# com 5.000 ouro + 5.000 diamantes e o convite do verificado (aceitar = ganha o selo, recusar = não ganha).
# A senha pode ser trocada pela variável PIZORK_PW no Render.
GIFT_USER = 'pizork_shorts'
GIFT_PW = os.environ.get('PIZORK_PW', 'pizorkandhaze')
GIFT_NEWS = {'id': 'dudzzx_vf_1', 'vf': 1, 'gift': {'d': 5000, 'c': 5000},
             'txt': 'Olá, aqui é o desenvolvedor do jogo DUDZZX Studios. Muito obrigado por ter jogado o nosso jogo, '
                    'mesmo que não irá divulgá-lo. É sempre uma honra tê-lo de volta.'}

# v15: códigos de resgate (atualização de Natal). Cada conta resgata cada código UMA vez só.
# Formato: 'CODIGO': {'c': ouro, 'd': diamantes, 'skin': 'id_da_skin'}   (os três são opcionais)
# Dá pra criar/trocar códigos sem mexer no código: no Render, crie a variável CODIGOS com um JSON, ex.:
#   {"NATAL2026": {"c": 500, "d": 50}, "FELIZNATAL": {"skin": "ump45_sangue"}}
# (as chaves do JSON valem em cima dos que estão aqui embaixo)
CODIGOS = {'NATAL2026': {'c': 1000, 'd': 100},
           'G36NOEL': {'skin': 'g36c_natal'}, 'SL8NOEL': {'skin': 'sl8_natal'}}
SELO_PW = os.environ.get('SELO_PW', 'Micael Eduardo')   # senha pra dar verificado e patente
try:
    CODIGOS.update({str(k).strip().upper(): v for k, v in json.loads(os.environ.get('CODIGOS') or '{}').items() if isinstance(v, dict)})
except ValueError:
    print('AVISO: a variável CODIGOS não é um JSON válido; usando só os códigos do server.py')

# Modo X-Treino: clicou, entra na fila. Se outro jogador clicar também, os dois caem na mesma partida 4x4
# (um contra o outro, o resto das vagas vira bot). Se ninguém aparecer em 10 s, joga contra bots.
XT_WAIT = 10
XT_NAMES = (['Kenji', 'Aiko', 'Ryu', 'Hana'], ['Viper', 'Ghost', 'Kuro', 'Raze'])
XT_LV = [2, 3, 2, 1]
BOT_DANO = 6                              # dano do bot por acerto (cabeça = x2)
xq = []                                   # fila do X-Treino: [jogador, hora que entrou]


# ------------------------------------------------------------------ armazenamento
class Store:
    def __init__(s):
        s.cache, s.codes, s.pool = {}, {}, None

    async def init(s):
        if DB_URL:
            import asyncpg
            u = urlsplit(DB_URL)   # asyncpg nao aceita channel_binding (vem na URL da Neon)
            q = urlencode([(k, v) for k, v in parse_qsl(u.query) if k != 'channel_binding'])
            for i in range(4):
                try:
                    s.pool = await asyncpg.create_pool(urlunsplit(u._replace(query=q)), min_size=1, max_size=3, statement_cache_size=0)
                    await s.pool.execute('CREATE TABLE IF NOT EXISTS accounts(username text PRIMARY KEY, code text UNIQUE, data jsonb NOT NULL)')
                    print('Contas: salvas no Postgres (DATABASE_URL).')
                    return
                except Exception as e:
                    print(f'ERRO ao conectar no banco (tentativa {i + 1}/4): {e!r}')
                    s.pool = None
                    await asyncio.sleep(3)
            print('AVISO: banco fora do ar. Usando arquivo local; confira a DATABASE_URL no Render.')
        if True:
            if os.path.exists(FILE):
                for u, d in json.load(open(FILE)).items():
                    s.cache[u], s.codes[d['code']] = d, u
                    if d.get('vf'):
                        VFU.add(u)
            print('AVISO: sem DATABASE_URL, contas salvas só em accounts.json (podem sumir no Render grátis).')

    async def _db(s, fn, *a):
        for i in range(3):
            try:
                return await fn(*a)
            except Exception:
                if i == 2:
                    raise
                await asyncio.sleep(0.6 * (i + 1))

    async def get(s, u):
        u = u.lower()
        if u in s.cache:
            return s.cache[u]
        if s.pool:
            r = await s._db(s.pool.fetchrow, 'SELECT data FROM accounts WHERE username=$1', u)
            if r:
                d = json.loads(r['data'])
                s.cache[u], s.codes[d['code']] = d, u
                if d.get('vf'):
                    VFU.add(u)
                return d
        return None

    async def by_code(s, c):
        u = s.codes.get(c)
        if u:
            return await s.get(u)
        if s.pool:
            r = await s._db(s.pool.fetchrow, 'SELECT username FROM accounts WHERE code=$1', c)
            if r:
                return await s.get(r['username'])
        return None

    async def put(s, d):
        u = d['user']
        s.cache[u], s.codes[d['code']] = d, u
        if s.pool:
            await s._db(s.pool.execute, 'INSERT INTO accounts(username,code,data) VALUES($1,$2,$3::jsonb) ON CONFLICT(username) DO UPDATE SET data=$3::jsonb',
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


def clean_own(o):
    o = {x for x in (o if isinstance(o, list) else []) if x in SKINS}
    return sorted(o | DEF_OWN)


# ---------------------------------------------------------------- anti-cheat (o servidor confere, não confia no jogo)
PRECO = {'camo': 499, 'neon': 599, 'magma': 799, 'sangue': 799, 'ouro': 999}
TETO = {'c': 5000, 'd': 300}              # máximo ganho offline por hora
FALHAS = {}


def salvar(a, m):
    """carteira e skins enviadas pelo jogo: limita o ganho e cobra as skins novas. False = corrigiu algo"""
    d, c, own = clamp(m.get('d')), clamp(m.get('c')), clean_own(m.get('own'))
    if a['user'] in STAFF or a['user'] in SPECIAL:
        a['wallet'], a['own'] = {'d': d, 'c': c}, own
        return True
    now, g = time.time(), a.get('ganho')
    if not g or now - g['t'] > 3600:
        g = a['ganho'] = {'t': now, 'c': 0, 'd': 0}
    w, ok = a['wallet'], True
    novas = [s for s in own if s not in a['own'] and s not in DEF_OWN]
    custo = sum(PRECO.get(s.split('_')[1], 10 ** 7) for s in novas)   # natal não se compra
    if d + custo > w.get('d', 0) + TETO['d'] - g['d']:
        ok, own, d, custo = False, a['own'], min(d, w.get('d', 0)), 0
    if c > w.get('c', 0) + TETO['c'] - g['c']:
        ok, c = False, w.get('c', 0)
    g['d'] += max(0, d + custo - w.get('d', 0))
    g['c'] += max(0, c - w.get('c', 0))
    a['wallet'], a['own'] = {'d': d, 'c': c}, own
    return ok


def vetor(v):
    ok = isinstance(v, list) and len(v) == 3 and all(isinstance(x, (int, float)) and abs(x) < 10000 for x in v)
    return v if ok else None


def anda(p, m):
    """recusa teleporte e velocidade impossível durante a luta"""
    s, pos, now = p.match, vetor(m.get('p')), time.time()
    if not pos:
        return False
    old = getattr(p, 'pos', None)
    if s.phase == 'fight' and old and not p.ck:
        if ((pos[0] - old[0]) ** 2 + (pos[2] - old[2]) ** 2) ** 0.5 > 14 * (now - p.pos_t) + 3:
            return False
    if pos != old:
        s.act = now
    p.pos, p.pos_t = pos, now
    return True


def clean_eq(e, own):
    e = e if isinstance(e, list) and len(e) == 2 else DEF_EQ
    return [e[i] if isinstance(e[i], str) and e[i] in own and WSLOT.get(wtype(e[i])) == i else DEF_EQ[i] for i in (0, 1)]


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


def restr_of(a):
    return {k: v for k, v in (a.get('restr') or {}).items() if v > time.time()}


async def full_snap(a):
    return {'adm': 1 if a['user'] == ADM_USER else 0, 'restr': restr_of(a), 'box': a.get('box', []), 'code': a['code'], 'name': a['name'], 'wallet': a['wallet'], 'own': a['own'], 'eq': a['eq'],
            'role': role_of(a['user']), 'friends': await names(a['friends']), 'reqs': reqs_of(a),
            'stats': a.get('stats') or {'k': 0, 'hs': 0, 'm': 0, 'w': 0, 'rp': 0}, 'hist': a.get('hist', []),
            'news': a.get('news', []), 'title': a.get('title', ''),
            'titles': list(TITLES) if a['user'] == ADM_USER else a.get('titles', []), 'inf': a.get('inf') or {}, 'ck': 1 if a.get('ck') else 0}


# títulos de glória e ranking
WN = {'g36c': 'G36', 'ump45': 'UMP', 'sl8': 'SL8', 'fx9d': 'Pistola', 'bnl': 'Doze'}
TITLES = {f'{t}_{w}': f'Rei da {n}' + (' (ouro)' if t == 'o' else '') for t in 'ro' for w, n in WN.items()}
TITLES.update(cranio='Esmaga Crânio', almas='Cheio de Almas', arena='Rei da Arena', medo='Amedrontador', caos='Rei do Caos')
CATS = list(WN) + ['w', 'rp']
DUO = range(8)


def val(a, c):
    st = a.get('stats') or {}
    return (st.get('wk') or {}).get(c, 0) if c in WN else st.get(c, 0)


async def all_accounts():
    d = {}
    if store.pool:
        for r in await store._db(store.pool.fetch, 'SELECT username, data FROM accounts'):
            d[r['username']] = json.loads(r['data'])
    d.update(store.cache)
    # contas da equipe e banidas ficam fora do ranking
    return [a for u, a in d.items() if u not in STAFF and u not in SPECIAL and not a.get('ban')]


def leader(accs, c):
    top = sorted(accs, key=lambda a: val(a, c), reverse=True)[:2]
    if not top or val(top[0], c) <= 0 or (len(top) > 1 and val(top[1], c) == val(top[0], c)):
        return None                        # empate não conta como top 1
    return top[0]['user']


async def award(a, accs, q=None):
    st = a.get('stats') or {}
    k, tops = st.get('k', 0), [leader(accs, c) == a['user'] for c in CATS]
    ok = [f'{t}_{w}' for w in WN for t, n in (('r', 100), ('o', 500)) if val(a, w) >= n]
    ok += [t for t, c in (('cranio', st.get('hs', 0) >= 200), ('almas', k >= 200),
                          ('arena', k >= 200 and leader(accs, 'xw') == a['user']),
                          ('medo', k >= 500 and any(tops)), ('caos', all(tops))) if c]
    new = [t for t in ok if t not in a.get('tgot', [])]
    for t in new:
        a.setdefault('tgot', []).append(t)
        a.setdefault('box', []).append({'id': secrets.token_hex(6), 'skins': [], 'c': 0, 'd': 0, 'titles': [t],
                                        'msg': 'Você conquistou o título ' + TITLES[t] + '! Abra o presente.'})
    if new:
        await store.put(a)
        if q:
            await q.send(t='box', box=a['box'])
            await toast(q, 'Novo título! Veja o presente nos convites.')


async def ranking(p):
    accs = await all_accounts()
    await award(p.acc, accs, p)
    out = {c: [[a['name'], val(a, c)] for a in sorted(accs, key=lambda a: val(a, c), reverse=True)[:10] if val(a, c) > 0] for c in CATS}
    await p.send(t='rank', r=out)


# ------------------------------------------------------------------ jogador / sala / partida
class P:
    def __init__(s, ws):
        s.ws, s.acc, s.code, s.name, s.role = ws, None, '', '', ''
        s.state, s.room, s.match, s.idx, s.team, s.hp, s.last, s.inv = 'menu', None, None, -1, 0, 100, 0.0, {}
        s.ck = {}                         # opções do menu cheat ligadas (só vale pra conta com ck)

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


class Bot:
    """Bot das partidas X-Treino. Quem move e mira é o celular do 'host' da partida; o servidor guarda a vida."""
    def __init__(s, idx, name, lv):
        s.idx, s.name, s.lv, s.team, s.hp, s.last, s.code, s.role = idx, name, lv, 1 if idx < 4 else 2, 100, 0.0, '', ''


class Room:
    def __init__(s, host):
        s.id, s.slots, s.host, s.match, s.xt = secrets.token_hex(3).upper(), [None] * 8, host, None, False
        s.slots[0] = host

    def members(s):
        return [p for p in s.slots if p]

    def state(s):
        return {'id': s.id, 'host': s.host.code, 'busy': bool(s.match),
                'slots': [{'code': p.code, 'name': p.name, 'role': p.role, 'title': p.acc.get('title', ''), 'eq': p.acc.get('eq')} if p else None for p in s.slots]}

    async def push(s):
        st = s.state()
        for p in s.members():
            await p.send(t='room', room=st)


class Match:
    def __init__(s, r):
        s.r, s.pl, s.round, s.phase, s.alive, s.w = r, r.members(), 0, 'wait', True, [0, 0]
        s.imune_ate = 0.0                 # time.time() até quando ninguém leva dano
        s.mode = '%dx%d' % (sum(1 for q in r.slots[:4] if q), sum(1 for q in r.slots[4:] if q))
        s.bots, s.host = [], s.pl[0]
        if r.xt:                          # X-Treino: vagas vazias viram bots
            s.mode = 'X-Treino 4x4'
            n = [0, 0]
            for i in range(8):
                if r.slots[i] is None:
                    tm = 0 if i < 4 else 1
                    s.bots.append(Bot(i, XT_NAMES[tm][n[tm] % 4], XT_LV[n[tm] % 4]))
                    n[tm] += 1
        s.act = time.time()
        if not r.xt:                      # um lado vazio: completa com bots
            for side in (0, 4):
                if not any(r.slots[side:side + 4]):
                    s.mode = 'Squad'
                    s.bots += [Bot(side + i, XT_NAMES[side // 4][i], XT_LV[i]) for i in range(len(s.pl))]
        for q in s.pl:
            q.idx = r.slots.index(q)
            q.team = 1 if q.idx < 4 else 2
            q.state, q.match, q.hp, q.mk, q.mhs = 'match', s, 100, 0, 0
            q.wk, q.gun = {}, ''

    def units(s):
        return s.pl + s.bots

    def hps(s):
        h = [0] * 8
        for q in s.units():
            h[q.idx] = q.hp
        return h

    async def bc(s, skip=None, **m):
        for q in list(s.pl):
            if q is not skip:
                await q.send(**m)

    async def run(s):
        info = [{'idx': q.idx, 'code': q.code, 'name': q.name, 'team': q.team, 'role': q.role} for q in s.pl]
        info += [{'idx': b.idx, 'code': '', 'name': b.name, 'team': b.team, 'role': '', 'bot': 1, 'lv': b.lv} for b in s.bots]
        for q in s.pl:
            await q.send(t='match', players=info, you=q.idx, host=s.host.idx, xt=1 if s.r.xt else 0)
        asyncio.create_task(s.parado())
        await asyncio.sleep(1)
        await s.round_start()

    async def parado(s):                  # 2min30 sem ninguém fazer nada = empate
        while s.alive:
            await asyncio.sleep(5)
            if s.alive and time.time() - s.act > 150:
                await s.bc(t='big', m='Partida parada por 2 minutos e meio: deu empate!')
                await s.finish(0)

    async def round_start(s):
        if not s.alive:
            return
        s.round += 1
        s.phase = 'count'
        for q in s.units():
            q.hp = 100
        await s.bc(t='round', n=s.round, w=s.w)
        await asyncio.sleep(4)
        if s.alive and s.phase == 'count':
            s.phase = 'fight'
            s.imune_ate = time.time() + IMUNE
            await s.bc(t='go', im=IMUNE)

    def alive_n(s, team):
        return sum(1 for q in s.units() if q.team == team and q.hp > 0)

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

    async def record(s, win):
        # guarda abates, headshots, vitorias, pontos de patente e historico de cada jogador
        for q in s.pl:
            a = q.acc
            st = a.setdefault('stats', {'k': 0, 'hs': 0, 'm': 0, 'w': 0, 'rp': 0})
            won = q.team == win
            st['m'] += 1
            st['w'] += 1 if won else 0
            st['k'] += q.mk
            st['hs'] += q.mhs
            st['rp'] += ((30 if won else 8) + 3 * q.mk + 2 * q.mhs) * (5 if st['rp'] < 300 else 1)   # fácil até Ouro
            wk = st.setdefault('wk', {})
            for g, n in q.wk.items():
                wk[g] = wk.get(g, 0) + n
            if won and s.mode == '1x1':
                st['xw'] = st.get('xw', 0) + 1
            h = a.setdefault('hist', [])
            h.insert(0, {'ts': int(time.time()), 'mode': s.mode, 'w': won, 'k': q.mk, 'hs': q.mhs})
            del h[30:]
            await store.put(a)
            await q.send(t='stats', stats=st, hist=h)
        accs = await all_accounts()
        for q in s.pl:
            await award(q.acc, accs, q)

    async def finish(s, win):
        s.alive = False
        await s.bc(t='end', w=win, sc=s.w)
        if win:
            await s.record(win)
        s.r.match = None
        for q in s.pl:
            q.match, q.state = None, 'lobby'
        if s.r.xt:
            await xt_close(s.r)
        else:
            await s.r.push()

    def mira(s, p, m, tg):
        """o tiro saiu de onde o jogador está e passa perto do alvo?"""
        o, d = vetor(m.get('o')), vetor(m.get('d'))
        v = next((q for q in s.units() if q.idx == tg), None)
        eu, alvo = getattr(p, 'pos', None), getattr(v, 'pos', None)
        if not (o and d and eu and alvo):
            return False
        n = sum(x * x for x in d) ** 0.5
        if not 0.9 < n < 1.1 or (o[0] - eu[0]) ** 2 + (o[2] - eu[2]) ** 2 > 16:
            return False
        r = [alvo[0] - o[0], alvo[1] + 1 - o[1], alvo[2] - o[2]]
        t = sum(r[i] * d[i] / n for i in range(3))
        return 0 < t < 95 and sum(x * x for x in r) - t * t < 4

    async def shot(s, p, m):
        if s.phase != 'fight' or p.hp <= 0:
            return
        w = 1 if m.get('w') == 1 else 0
        dano, gap = ARMAS[w]
        try:                              # v14: dano e cadência vêm da arma equipada naquele slot
            wt = wtype(p.acc['eq'][w])
            if WSLOT.get(wt) == w:
                dano, gap = WSTAT[wt]
                p.gun = wt
            else:
                p.gun = 'sl8' if w else 'g36c'
        except (TypeError, KeyError, IndexError, AttributeError):
            pass
        now = time.time()
        if p.ck.get('ohk'):
            dano = 100                    # menu cheat: hit kill
        if now - p.last < (0.02 if p.ck.get('rf') else gap * 0.6):      # anti-metralhadora (tiro rápido libera)
            return
        p.last = s.act = now
        try:
            h = int(m.get('h', 0))
        except (TypeError, ValueError):
            h = 0
        tg = m.get('tg', -1)
        if h in (1, 2) and not p.ck and not s.mira(p, m, tg):
            h = 0                          # tiro impossível: sem dano
        await s.bc(skip=p, t='shot', i=p.idx, o=m.get('o'), d=m.get('d'), w=w, h=h, tg=tg)
        if h in (1, 2):
            await s.hit(p, tg, dano * (2 if h == 2 else 1), h == 2)

    async def hit(s, p, tg, dano, head):
        v = next((q for q in s.units() if q.idx == tg), None)
        if v and v.team != p.team and v.hp > 0:
            if getattr(v, 'ck', {}).get('god'):   # menu cheat: modo deus
                return
            if time.time() < s.imune_ate:     # 1s de imunidade no começo do round: o tiro não causa dano
                if p in s.pl:
                    await p.send(t='im')
                return
            v.hp = max(0, v.hp - dano)
            await s.bc(t='hp', h=s.hps(), by=p.idx, tg=v.idx)
            if v.hp <= 0:
                if p in s.pl:
                    p.mk += 1
                    g = p.gun or 'g36c'
                    p.wk[g] = p.wk.get(g, 0) + 1
                    p.mhs += 1 if head else 0
                await s.bc(t='kill', k=p.idx, v=v.idx)
                asyncio.create_task(s.check())

    async def bot_shot(s, p, m):
        # só o host da partida mexe nos bots
        if s.phase != 'fight' or p is not s.host:
            return
        try:
            i, h = int(m.get('i', -1)), int(m.get('h', 0))
        except (TypeError, ValueError):
            return
        b = next((x for x in s.bots if x.idx == i), None)
        now = time.time()
        if not b or b.hp <= 0 or now - b.last < 0.2:
            return
        b.last = now
        tg = m.get('tg', -1)
        await s.bc(skip=p, t='shot', i=b.idx, o=m.get('o'), d=m.get('d'), w=0, h=h, tg=tg)
        if h in (1, 2):
            await s.hit(b, tg, BOT_DANO * (2 if h == 2 else 1), h == 2)

    async def bot_state(s, p, m):
        b = m.get('b')
        if p is s.host and isinstance(b, list) and len(b) <= 8:
            for e in b:
                if isinstance(e, list) and len(e) > 3:
                    for x in s.bots:
                        if x.idx == e[0]:
                            x.pos = vetor(e[1:4])
            await s.bc(skip=p, t='bst', b=b)


async def match_drop(p):
    s = p.match
    if not s:
        return
    if p in s.pl:
        s.pl.remove(p)
    p.match = None
    if not s.alive:
        return
    await s.bc(t='gone', i=p.idx)
    if s.bots and s.pl:               # X-Treino: quem ficou continua contra os bots
        if s.host is p:
            s.host = s.pl[0]
            await s.host.send(t='bhost')
        asyncio.create_task(s.check())
        return
    t1, t2 = any(q.team == 1 for q in s.pl), any(q.team == 2 for q in s.pl)
    if t1 and t2:
        asyncio.create_task(s.check())
        return
    s.phase, s.alive = 'over', False
    if s.pl:
        await s.bc(t='end', w=1 if t1 else 2, sc=s.w)
        await s.record(1 if t1 else 2)
        for q in s.pl:
            q.match, q.state = None, 'lobby'
    s.r.match = None
    if s.r.xt:
        asyncio.create_task(xt_close(s.r))
    else:
        asyncio.create_task(s.r.push())


async def room_new(p):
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
        if not r.xt:
            await r.push()


# ------------------------------------------------------------------ X-Treino (fila de 10 s)
def xq_remove(p):
    xq[:] = [e for e in xq if e[0] is not p]
    if p.state == 'queue':
        p.state = 'menu'


async def xq_join(p):
    if p.match:
        return
    if p.room:
        await room_leave(p)
    xq_remove(p)
    xq.append([p, time.time()])
    p.state = 'queue'
    iguais = [e[0] for e in xq]
    if len(iguais) >= 2:              # já tinha alguém esperando: mesma partida
        await xt_start(iguais[:8])
    else:
        await p.send(t='xq', sec=XT_WAIT)


async def xt_start(ps):
    for q in ps:
        xq_remove(q)
    r = Room(ps[0])
    r.xt, r.slots = True, [None] * 8
    order = [0, 4, 1, 5, 2, 6, 3, 7]  # um de cada lado, alternando
    for q, i in zip(ps, order):
        r.slots[i], q.room, q.state, q.inv = q, r, 'lobby', {}
    rooms[r.id] = r
    r.match = Match(r)
    asyncio.create_task(r.match.run())


async def xt_close(r):
    for q in r.members():
        q.room, q.state = None, 'menu'
        await q.send(t='room', room=None)
    rooms.pop(r.id, None)


async def xq_tick():
    now = time.time()
    for p, t0 in list(xq):
        if now - t0 >= XT_WAIT:       # ninguém apareceu: vai contra bots
            xq_remove(p)
            await p.send(t='xsolo')


async def room_invite(p, to):
    r = p.room
    if not r:                             # convite direto da tela de amigos
        await room_new(p)
        r = p.room
    if not r or r.match:
        return await toast(p, 'Não dá para convidar agora.')
    if all(r.slots[i] for i in DUO):
        return await toast(p, 'A sala está cheia.')
    q = players.get(to)
    if to not in p.acc['friends'] or not q or q.state in ('match', 'queue'):
        return await toast(p, 'Seu amigo está offline ou em partida.')
    if q.room is r:
        return
    q.inv[r.id] = {'from': p.code, 'name': p.name, 'role': p.role}
    await send_invs(q)
    await toast(q, p.name + ' te convidou para uma sala!')
    await toast(p, 'Convite enviado!')


async def room_accept(p, rid):
    r = rooms.get(rid)
    p.inv.pop(rid, None)
    xq_remove(p)
    if not r or r.xt or r.match or all(r.slots[i] for i in DUO) or p.state == 'match':
        await send_invs(p)
        return await toast(p, 'Essa sala não está mais disponível.')
    if p.room and p.room is not r:
        await room_leave(p)
    cnt = [sum(1 for q in r.slots[:4] if q), sum(1 for q in r.slots[4:] if q)]
    order = list(range(8))              # amigo entra no mesmo time (squad)
    slot = next(i for i in order if i in DUO and r.slots[i] is None)
    r.slots[slot], p.room, p.state = p, r, 'lobby'
    await send_invs(p)
    await r.push()


async def room_start(p):
    r = p.room
    if not r or r.host is not p or r.match:
        return
    r.match = Match(r)
    asyncio.create_task(r.match.run())


async def leave_all(p):
    xq_remove(p)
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
    # v16: ao pesquisar o ID o amigo já é adicionado na hora (sem precisar aceitar)
    for a, b in ((me, tgt), (tgt, me)):
        a['reqs'] = [r for r in a['reqs'] if r['code'] != b['code']]
        if b['code'] not in a['friends']:
            a['friends'].append(b['code'])
    await store.put(me)
    await store.put(tgt)
    for a in (me, tgt):
        q = players.get(a['code'])
        if q:
            await push_fl(q)
    q = players.get(tgt['code'])
    if q:
        await toast(q, me['name'] + ' te adicionou como amigo!')
    await toast(p, tgt['name'] + ' adicionado aos seus amigos!')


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
    if a.get('ban'):
        return await p.send(t='ban', m=a['ban'])
    old = players.get(a['code'])
    if old and old is not p:
        await leave_all(old)
        try:
            await old.ws.close()
        except Exception:
            pass
    FALHAS.pop(a['user'], None)
    p.acc, p.code, p.name, p.role = a, a['code'], a['name'], role_of(a['user'])
    players[p.code] = p
    await p.send(t='auth', ok=True, user=a['user'], token=tok, acc=await full_snap(a), persist=bool(store.pool))
    for m in a.pop('avisos', []):
        await p.send(t='big', m=m)
        await store.put(a)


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
    if t == 'log':                         # 8 tentativas a cada 5 minutos por conta
        f = [x for x in FALHAS.get(user.lower(), []) if time.time() - x < 300]
        if len(f) >= 8:
            return await auth_err(p, 'Muitas tentativas. Espere 5 minutos.')
        FALHAS[user.lower()] = f + [time.time()]
    if t == 'reg':
        if user.lower() in STAFF or user.lower() in SPECIAL or user.lower() == GIFT_USER:
            return await auth_err(p, 'Esse nome é reservado.')
        if a:
            return await auth_err(p, 'Esse usuário já existe.')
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
    STAFF_PASSWORDS=dudzzx=SENHA1;dh_adm=SENHA2;gusta_adm=SENHA3;vnd_adm=SENHA4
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


async def news_answer(p, m):
    a = p.acc
    nid, ok = str(m.get('id', '')), bool(m.get('ok'))
    item = next((n for n in a.get('news', []) if n.get('id') == nid), None)
    if not item:
        return await p.send(t='acc', acc=await full_snap(a))
    a['news'] = [n for n in a['news'] if n is not item]
    g = item.get('gift') or {}
    a['wallet']['d'] = clamp(a['wallet'].get('d', 0) + g.get('d', 0))
    a['wallet']['c'] = clamp(a['wallet'].get('c', 0) + g.get('c', 0))
    pin_inf(a)
    if item.get('vf') and ok:
        a['vf'] = True
        VFU.add(a['user'])
        p.role = role_of(a['user'])
    dirty.discard(a['user'])
    await store.put(a)
    await p.send(t='acc', acc=await full_snap(a))
    await p.send(t='nwok', vf=1 if a.get('vf') else 0, ok=1 if ok else 0, d=g.get('d', 0), c=g.get('c', 0))
    if p.room and not p.room.xt:
        await p.room.push()
    for c in a['friends']:            # amigos online já veem o selo
        q = players.get(c)
        if q:
            await push_fl(q)


async def redeem(p, m):
    """Resgate de código: confere, entrega ouro/diamantes/skin e marca na conta pra não repetir."""
    a, now = p.acc, time.time()
    if now - getattr(p, 'cod_t', 0) < 1.5:      # evita ficar chutando código em sequência
        return await p.send(t='coderr', m='Calma! Espere um instante e tente de novo.')
    p.cod_t = now
    code = re.sub(r'[^A-Z0-9_-]', '', str(m.get('c', '')).upper())[:24]
    item = CODIGOS.get(code)
    if not code or not item:
        return await p.send(t='coderr', m='Código inválido.')
    used = a.setdefault('cods', [])
    if code in used:
        return await p.send(t='coderr', m='Você já resgatou este código.')
    c, d = clamp(item.get('c', 0)), clamp(item.get('d', 0))
    skin = str(item.get('skin', ''))
    skin = skin if skin in SKINS else ''
    if skin and skin in a['own']:
        if not (c or d):                        # só dava uma skin que a pessoa já tem: não gasta o código
            return await p.send(t='coderr', m='Você já tem a skin deste código.')
        skin = ''
    used.append(code)
    a['wallet']['c'] = clamp(a['wallet'].get('c', 0) + c)
    a['wallet']['d'] = clamp(a['wallet'].get('d', 0) + d)
    if skin:
        a['own'] = clean_own(list(a['own']) + [skin])
    pin_inf(a)
    dirty.discard(a['user'])
    await store.put(a)
    await p.send(t='acc', acc=await full_snap(a))
    await p.send(t='codok', c=c, d=d, skin=skin)


async def seed_gift():
    a = await store.get(GIFT_USER)
    if not a:
        salt = secrets.token_hex(8)
        a = {'user': GIFT_USER, 'name': GIFT_USER, 'code': await new_code(), 'salt': salt, 'hash': await hash_pw(GIFT_PW, salt),
             'tokens': [], 'friends': [], 'reqs': [], 'created': time.time(), 'own': clean_own([]), 'eq': list(DEF_EQ),
             'wallet': {'d': 1500, 'c': 0}, 'news': [dict(GIFT_NEWS)], 'news_done': [GIFT_NEWS['id']]}
        await store.put(a)
        print(f'Conta criada: {GIFT_USER} (com a mensagem do desenvolvedor)')
    elif GIFT_NEWS['id'] not in a.get('news_done', []):
        a.setdefault('news', []).append(dict(GIFT_NEWS))
        a.setdefault('news_done', []).append(GIFT_NEWS['id'])
        await store.put(a)


async def seed_special():
    for u, c in SPECIAL.items():
        a = await store.get(u)
        if not a:
            salt = secrets.token_hex(8)
            a = {'user': u, 'name': c.get('name', u), 'code': await new_code(), 'salt': salt, 'hash': await hash_pw(c['pw'], salt), 'tokens': [],
                 'friends': [], 'reqs': [], 'created': time.time(), 'own': clean_own([]), 'eq': list(DEF_EQ), 'wallet': {'d': 1500, 'c': 0}}
            print(f'Conta criada: {u}')
        elif not hmac.compare_digest(await hash_pw(c['pw'], a['salt']), a['hash']):
            a['salt'] = secrets.token_hex(8)
            a['hash'], a['tokens'] = await hash_pw(c['pw'], a['salt']), []
            print(f'Senha de {u} atualizada.')
        a['vf'], a['inf'], a['ck'] = True, dict(c['inf']), c['ck']
        VFU.add(u)
        st = a.setdefault('stats', {'k': 0, 'hs': 0, 'm': 0, 'w': 0, 'rp': 0})
        st['rp'] = max(st.get('rp', 0), RP_MAX)
        pin_inf(a)
        await store.put(a)


# ---------------------------------------------------------------- Sistema UI (só a conta de dono)
ADM_USER = 'ceo_full'
BAN_MSG = ('Olá jogador, sua conduta não foi aceita pelas nossas normas de uso. Desculpe pelo momento '
           'constrangedor. Crie uma conta novamente e jogue com uma conduta melhor.')
MSG_MAX = 140


async def admin(p, m):
    if p.acc['user'] != ADM_USER:          # conferido no servidor: ninguém mais consegue usar
        return
    async def out(ok, txt, **k):
        await p.send(t='admr', ok=ok, m=txt, **k)
    op, txt = str(m.get('op', '')), str(m.get('msg', '')).strip()
    if len(txt) > (MSG_MAX if op in ('gmsg', 'pmsg') else 300):
        return await out(False, 'Não dá para escrever um texto desse tamanho.')
    if op == 'gmsg':
        if not txt:
            return await out(False, 'Escreva a mensagem.')
        alvo = list(players.values())
        for q in alvo:
            await q.send(t='big', m=txt)
        return await out(True, f'Mensagem enviada para {len(alvo)} jogador(es) online.')
    code = str(m.get('id', '')).strip().upper()
    a = await store.by_code(code) if code else None
    if op == 'who':
        return await p.send(t='admw', id=code, name=a['name'] if a else '')
    if not a:
        return await out(False, 'ID não encontrado.')
    q = players.get(code)
    if op in ('vf', 'rank'):
        if ' '.join(str(m.get('pw', '')).split()).lower() != SELO_PW.lower():
            await asyncio.sleep(1)
            return await out(False, 'Senha errada.')
        if op == 'vf':
            a['vf'] = True
            VFU.add(a['user'])
        else:
            st = a.setdefault('stats', {'k': 0, 'hs': 0, 'm': 0, 'w': 0, 'rp': 0})
            st['rp'] = max(0, min(22, clamp(m.get('rk'), 22))) * 50
        await store.put(a)
        if q:
            q.role = role_of(a['user'])
            await q.send(t='acc', acc=await full_snap(a))
            await toast(q, 'Você recebeu o verificado!' if op == 'vf' else 'Sua patente mudou!')
        return await out(True, 'Feito: ' + a['name'])
    if op == 'pmsg':
        if not txt:
            return await out(False, 'Escreva a mensagem.')
        if not q:
            return await out(False, a['name'] + ' está offline. Envie quando estiver online.')
        await q.send(t='big', m=txt, forte=1)
    elif op == 'ban':
        if a['user'] == ADM_USER:
            return await out(False, 'Você não pode banir a conta de dono.')
        a['ban'] = txt or BAN_MSG
        if q:
            await q.send(t='ban', m=a['ban'])
            await leave_all(q)
            q.acc = None
    elif op == 'unban':
        if not a.pop('ban', None):
            return await out(False, a['name'] + ' não está banido.')
        a.setdefault('avisos', []).append(txt or 'Sua conta foi desbanida. Bom jogo!')
    elif op == 'restr':
        modes = [x for x in m.get('modes', []) if x in ('cs', 'br', 'gl', 'on')]
        days = clamp(m.get('days'), 30)
        if not modes:
            return await out(False, 'Escolha pelo menos um modo.')
        r = restr_of(a)
        for k in modes:                    # 0 dias = retira a restrição
            if days:
                r[k] = time.time() + days * 86400
            else:
                r.pop(k, None)
        a['restr'] = r
        if q:
            if 'on' in r:
                xq_remove(q)
                await room_leave(q)
            await q.send(t='acc', acc=await full_snap(a))
            await q.send(t='restr')
    elif op == 'gift':
        skins = [x for x in m.get('skins', []) if x in SKINS]
        c, d = clamp(m.get('c')), clamp(m.get('d'))
        titles = [x for x in m.get('titles', []) if x in TITLES]
        if not (skins or c or d or titles):
            return await out(False, 'Escolha uma skin, título, ouro ou diamantes.')
        a.setdefault('box', []).append({'id': secrets.token_hex(6), 'skins': skins, 'c': c, 'd': d, 'titles': titles,
                                        'msg': txt or 'O player CEO Full te deu este presente, abra!'})
        if q:
            await q.send(t='box', box=a['box'])
            await toast(q, 'Você recebeu um presente! Veja na aba de convites.')
    else:
        return
    await store.put(a)
    await out(True, 'Feito: ' + a['name'])


async def gift_open(p, gid):
    a = p.acc
    g = next((x for x in a.get('box', []) if x['id'] == gid), None)
    if not g:
        return
    a['box'] = [x for x in a['box'] if x is not g]
    a['own'] = clean_own(list(a['own']) + g['skins'])
    a['titles'] = sorted(set(a.get('titles', [])) | set(g.get('titles', [])))
    for k in ('c', 'd'):
        a['wallet'][k] = clamp(a['wallet'].get(k, 0) + g[k])
    pin_inf(a)
    dirty.discard(a['user'])
    await store.put(a)
    await p.send(t='acc', acc=await full_snap(a))


async def handle(p, m):
    t = m.get('t')
    a = p.acc
    if t == 'adm':
        return await admin(p, m)
    if t == 'rank':
        return await ranking(p)
    if t == 'title':
        tid = str(m.get('id', ''))
        if not tid or (tid in TITLES and (tid in a.get('titles', []) or a['user'] == ADM_USER)):
            a['title'] = tid
            await store.put(a)
            await p.send(t='acc', acc=await full_snap(a))
            if p.room and not p.room.xt:
                await p.room.push()
        return
    if t == 'gop':
        return await gift_open(p, str(m.get('id', '')))
    if t in ('rc', 'ra', 'rs', 'xq') and 'on' in restr_of(a):
        return await toast(p, 'Sua conta está proibida de jogar online por enquanto.')
    if t == 'rc':
        xq_remove(p)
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
        if r and not r.match and isinstance(sl, int) and sl in DUO and r.slots[sl] is None:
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
    elif t == 'sv':
        certo = salvar(a, m)
        a['eq'] = clean_eq(m.get('eq'), a['own'])
        pin_inf(a)
        dirty.add(a['user'])
        if not certo:
            await p.send(t='acc', acc=await full_snap(a))
    elif t == 'ck':
        p.ck = {k: bool(m.get(k)) for k in ('god', 'ohk', 'rf')} if a.get('ck') else {}
    elif t == 'me':
        await p.send(t='acc', acc=await full_snap(a))
    elif t == 'out':
        a['tokens'] = [x for x in a['tokens'] if x != tokh(str(m.get('tok', '')))]
        await store.put(a)
    elif t == 'emo':
        if p.room and not p.match and m.get('i') in (0, 1, 2, 3):
            for q in p.room.members():
                if q is not p:
                    await q.send(t='emo', code=p.code, i=m['i'])
    elif t == 'st' and p.match:
        if not anda(p, m):
            return
        await p.match.bc(skip=p, **{**m, 'i': p.idx})
    elif t == 'sh' and p.match:
        await p.match.shot(p, m)
    elif t == 'bsh' and p.match:
        await p.match.bot_shot(p, m)
    elif t == 'bst' and p.match:
        await p.match.bot_state(p, m)
    elif t == 'xq':
        await xq_join(p)
    elif t == 'xl':
        xq_remove(p)
    elif t == 'nw':
        await news_answer(p, m)
    elif t == 'cod':
        await redeem(p, m)


async def ws_handler(req):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=2 ** 16)
    await ws.prepare(req)
    p = P(ws)
    seg, qtd = 0, 0
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            if int(time.time()) != seg:
                seg, qtd = int(time.time()), 0
            qtd += 1
            if qtd > 90:                    # inundação de mensagens: derruba
                await ws.close()
                break
            try:
                m = json.loads(msg.data)
                if not isinstance(m, dict):
                    continue
            except ValueError:
                continue
            try:
                if m.get('t') in ('reg', 'log', 'tok'):
                    await do_auth(p, m)
                elif p.acc:
                    await handle(p, m)
            except Exception:
                traceback.print_exc()
                await (auth_err(p, 'Erro no servidor. Tente de novo.') if not p.acc else toast(p, 'Erro no servidor. Tente de novo.'))
    finally:
        if p.acc:
            await leave_all(p)
    return ws


async def loops():
    n = 0
    while True:
        await asyncio.sleep(1)
        n += 1
        try:
            await xq_tick()
        except Exception:
            traceback.print_exc()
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
        if os.path.isfile(f) and n.lower().endswith(('.glb', '.webp', '.png', '.jpg', '.jpeg', '.mp3', '.mp4', '.ogg', '.wav')):
            return web.FileResponse(f, headers={'Cache-Control': 'public, max-age=86400'})
    raise web.HTTPNotFound()


async def manifest(_):
    # lista de tudo que a tela de carregamento precisa baixar
    ext = ('.glb', '.webp', '.png', '.jpg', '.jpeg', '.mp3', '.mp4', '.ogg', '.wav')
    nomes = set()
    for d in (os.path.join(ROOT, 'assets'), ROOT):
        if os.path.isdir(d):
            nomes.update(n for n in os.listdir(d) if n.lower().endswith(ext))
    # nome -> versão (muda só quando o conteúdo do arquivo muda)
    out = {}
    for n in sorted(nomes):
        p = next(p for p in (os.path.join(ROOT, 'assets', n), os.path.join(ROOT, n)) if os.path.isfile(p))
        if n not in VERSOES:
            with open(p, 'rb') as fh:
                VERSOES[n] = hashlib.md5(fh.read()).hexdigest()[:10]
        out[n] = VERSOES[n]
    return web.json_response(out, headers={'Cache-Control': 'no-store'})


VERSOES = {}
# service worker: entrega os arquivos salvos no celular, sem baixar de novo
SW = '''
self.addEventListener('install', () => self.skipWaiting());
self.addEventListener('activate', e => e.waitUntil(self.clients.claim()));
self.addEventListener('fetch', e => {
  const q = e.request;
  if (q.method !== 'GET' || !new URL(q.url).pathname.startsWith('/assets/')) return;
  e.respondWith((async () => {
    const c = await caches.open('rs-assets'), r = await c.match(q.url);
    if (!r) return fetch(q);
    const m = /bytes=(\\d+)-(\\d*)/.exec(q.headers.get('range') || '');
    if (!m) return r;
    const b = await r.blob(), ini = +m[1], fim = m[2] ? +m[2] : b.size - 1;
    return new Response(b.slice(ini, fim + 1), {status: 206, headers: {
      'Content-Type': r.headers.get('Content-Type'), 'Content-Length': String(fim - ini + 1),
      'Content-Range': 'bytes ' + ini + '-' + fim + '/' + b.size, 'Accept-Ranges': 'bytes'}});
  })());
});
'''


async def sw(_):
    return web.Response(text=SW, content_type='application/javascript', headers={'Cache-Control': 'no-cache'})


async def start_bg(app):
    await store.init()
    await seed_special()
    await seed_staff()
    await seed_gift()
    app['bg'] = asyncio.create_task(loops())


app = web.Application(middlewares=[cors])
app.add_routes([web.get('/', index), web.get('/ping', ping), web.get('/ws', ws_handler), web.get('/assets/{n}', asset), web.get('/manifest', manifest), web.get('/sw.js', sw)])
app.on_startup.append(start_bg)

if __name__ == '__main__':
    web.run_app(app, host='0.0.0.0', port=int(os.environ.get('PORT', 8080)))
