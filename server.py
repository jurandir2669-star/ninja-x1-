"""Servidor do NINJA X1 — serve o jogo e liga os dois jogadores (WebSocket).
Rodar local:  pip install -r requirements.txt  &&  python server.py   ->  http://localhost:8080
"""
import asyncio, json, os, time
from aiohttp import web, WSMsgType

ROOT = os.path.dirname(os.path.abspath(__file__))
ARMAS = {0: (14, 0.07), 1: (34, 0.38)}   # G36C, SL8 -> (dano no corpo, intervalo minimo em s). Tiro na cabeca = dano x2
VITORIAS = 3                              # melhor de 5 rounds
players, queue = {}, []
pend = {}   # pedidos de amizade guardados ate a pessoa entrar no jogo


class P:
    def __init__(s, ws, code, name, friends):
        s.ws, s.code, s.name, s.friends = ws, code, name, set(friends)
        s.state, s.match, s.hp, s.wins, s.last = 'menu', None, 100, 0, 0.0

    async def send(s, **m):
        try:
            await s.ws.send_str(json.dumps(m))
        except Exception:
            pass


class Match:
    def __init__(s, a, b):
        s.p, s.round, s.phase, s.alive = [a, b], 0, 'wait', True
        for x in s.p:
            x.state, x.match, x.wins = 'match', s, 0

    def opp(s, p):
        return s.p[1] if p is s.p[0] else s.p[0]

    async def start_round(s):
        if not s.alive:
            return
        s.round += 1
        s.phase = 'count'
        for i, p in enumerate(s.p):
            p.hp = 100
            await p.send(t='round', n=s.round, sp=i, w=[s.p[0].wins, s.p[1].wins])
        await asyncio.sleep(4)
        if s.alive and s.phase == 'count':
            s.phase = 'fight'
            for p in s.p:
                await p.send(t='go')

    async def kill(s, winner):
        s.phase = 'over'
        winner.wins += 1
        sc = [s.p[0].wins, s.p[1].wins]
        for p in s.p:
            await p.send(t='rd', w=winner.code, sc=sc)
        await asyncio.sleep(6)
        if not s.alive:
            return
        if winner.wins >= VITORIAS:
            for p in s.p:
                await p.send(t='end', w=winner.code, sc=sc)
                p.state, p.match = 'menu', None
            s.alive = False
        else:
            await s.start_round()

    async def shot(s, p, m):
        if s.phase != 'fight' or p.hp <= 0:
            return
        w = 1 if m.get('w') == 1 else 0
        dano, gap = ARMAS[w]
        now = time.time()
        if now - p.last < gap * 0.6:      # anti-metralhadora
            return
        p.last = now
        o, h = s.opp(p), int(m.get('h', 0))
        await o.send(t='shot', o=m.get('o'), d=m.get('d'), w=w, h=h)
        if h and o.hp > 0:
            o.hp = max(0, o.hp - dano * (2 if h == 2 else 1))
            await p.send(t='hp', a=p.hp, b=o.hp)
            await o.send(t='hp', a=o.hp, b=p.hp)
            if o.hp <= 0:
                s.phase = 'over'
                asyncio.create_task(s.kill(p))


async def leave(p):
    if p in queue:
        queue.remove(p)
    if players.get(p.code) is p:
        del players[p.code]
    m = p.match
    if m and m.alive:
        m.alive = False
        o = m.opp(p)
        o.state, o.match = 'menu', None
        await o.send(t='left')
    p.state, p.match = 'menu', None


async def try_match(p):
    for q in queue:
        if q is not p and (q.code in p.friends or p.code in q.friends):
            queue.remove(q)
            if p in queue:
                queue.remove(p)
            m = Match(p, q)
            for i, x in enumerate(m.p):
                await x.send(t='match', opp={'code': m.opp(x).code, 'name': m.opp(x).name}, sp=i)
            await asyncio.sleep(1)
            asyncio.create_task(m.start_round())
            return
    if p not in queue:
        queue.append(p)
    p.state = 'queue'


async def ws_handler(req):
    ws = web.WebSocketResponse(heartbeat=20, max_msg_size=2 ** 16)
    await ws.prepare(req)
    me = None
    try:
        async for msg in ws:
            if msg.type != WSMsgType.TEXT:
                continue
            try:
                m = json.loads(msg.data)
            except ValueError:
                continue
            t = m.get('t')
            fr = [str(c)[:8].upper() for c in m.get('friends', [])][:30]
            if t == 'hello':
                code = str(m.get('code', ''))[:8].upper()
                if not code:
                    continue
                old = players.get(code)
                if old:
                    await leave(old)
                    await old.ws.close()
                me = P(ws, code, str(m.get('name', 'Ninja'))[:14], fr)
                players[code] = me
                await me.send(t='ok')
                for pm in pend.pop(code, []):
                    await me.send(**pm)
            elif me is None:
                continue
            elif t in ('fq', 'fa'):   # pedido de amizade / aceite
                to = str(m.get('to', ''))[:8].upper()
                if not to or to == me.code:
                    continue
                msg = {'t': t, 'from': me.code, 'name': me.name}
                if to in players:
                    await players[to].send(**msg)
                elif msg not in pend.setdefault(to, []):
                    pend[to].append(msg)
            elif t == 'fr':
                me.friends = set(fr)
            elif t == 'nm':
                me.name = str(m.get('name', 'Ninja'))[:14]
            elif t == 'q' and me.state == 'menu':
                await try_match(me)
            elif t == 'uq' and me.state == 'queue':
                if me in queue:
                    queue.remove(me)
                me.state = 'menu'
            elif t == 'lv':
                if me in queue:
                    queue.remove(me)
                me.state = 'menu'
                if me.match:
                    me.match.alive = False
                    o = me.match.opp(me)
                    o.state, o.match = 'menu', None
                    await o.send(t='left')
                    me.match = None
            elif t == 'st' and me.match:
                await me.match.opp(me).send(**m)
            elif t == 'sh' and me.match:
                await me.match.shot(me, m)
    finally:
        if me:
            await leave(me)
    return ws


async def status_loop():
    while True:
        await asyncio.sleep(2)
        for p in list(players.values()):
            fs = {c: [players[c].name, players[c].state] for c in p.friends if c in players}
            await p.send(t='fs', f=fs)


@web.middleware
async def cors(req, handler):
    r = await handler(req)
    r.headers['Access-Control-Allow-Origin'] = '*'
    return r


async def index(_):
    return web.FileResponse(os.path.join(ROOT, 'index.html'))


async def asset(req):
    # aceita os arquivos tanto na pasta assets/ quanto soltos ao lado do server.py (facilita subir pelo celular)
    n = os.path.basename(req.match_info['n'])
    for d in (os.path.join(ROOT, 'assets'), ROOT):
        f = os.path.join(d, n)
        if os.path.isfile(f):
            return web.FileResponse(f)
    raise web.HTTPNotFound()


async def ping(_):
    return web.Response(text='ok')


async def start_bg(app):
    app['bg'] = asyncio.create_task(status_loop())


app = web.Application(middlewares=[cors])
app.add_routes([web.get('/', index), web.get('/ping', ping), web.get('/ws', ws_handler),
                web.get('/assets/{n}', asset)])
app.on_startup.append(start_bg)

if __name__ == '__main__':
    web.run_app(app, host='0.0.0.0', port=int(os.environ.get('PORT', 8080)))
