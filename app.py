"""Backend do site de consulta de placas - pagamentos PIX (AnubisPay + BlackPay).

Serve o site estatico e expoe a API de pagamento:
  POST /api/pagamento/criar     -> cria cobranca PIX (AnubisPay, fallback BlackPay)
  GET  /api/pagamento/status    -> consulta status da transacao
  POST /api/webhooks/anubispay  -> recebe notificacoes da AnubisPay
  POST /api/webhooks/blackpay   -> recebe notificacoes da BlackPay

Variaveis de ambiente:
  ANUBIS_API_KEY, BLACKPAY_API_KEY, BLACKPAY_WEBHOOK_SECRET,
  SITE_DIR (pasta do site estatico), PORT
"""
import os, json, time, uuid, hmac, hashlib, logging, io, base64, re, urllib.parse
from functools import wraps

import requests
import qrcode
from flask import Flask, request, jsonify, send_from_directory, abort, redirect

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
def _site_dir():
    for cand in (os.environ.get('SITE_DIR'), os.path.join(BASE_DIR, 'site'), os.path.join(BASE_DIR, '..', 'site')):
        if cand and os.path.isdir(cand):
            return cand
    return os.path.join(BASE_DIR, 'site')
SITE_DIR = _site_dir()
ANUBIS_BASE = 'https://api.anubispay.net/v1'
BLACKPAY_BASE = 'https://blackpays.online/api/public/v1'
DATA_DIR = os.path.join(BASE_DIR, 'data')
os.makedirs(DATA_DIR, exist_ok=True)
ORDERS_FILE = os.path.join(DATA_DIR, 'pedidos.json')
WEBHOOK_LOG = os.path.join(DATA_DIR, 'webhooks.log')
VISITS_FILE = os.path.join(DATA_DIR, 'visitas.json')
PAGOS_FILE = os.path.join(DATA_DIR, 'pagamentos.json')
FALLBACK_DOC = re.sub(r'\D', '', os.environ.get('CNPJ_PADRAO', '70344808000171'))
MARKUP = float(os.environ.get('MARKUP_PCT', '110')) / 100.0

logging.basicConfig(level=logging.INFO)
log = logging.getLogger('pagamento')

app = Flask(__name__, static_folder=None)


def _load_visits():
    try:
        with open(VISITS_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _save_visits(v):
    tmp = VISITS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(v, f)
    os.replace(tmp, VISITS_FILE)


@app.before_request
def contar_visita():
    if request.method != 'GET':
        return
    p = request.path
    if p.startswith('/api/') or not (p == '/' or p.endswith('.html')):
        return
    ua = request.headers.get('User-Agent', '')
    ua_low = ua.lower()
    bots = ('bot', 'crawl', 'spider', 'slurp', 'curl', 'wget', 'python', 'uptimerobot',
            'headless', 'monitor', 'pingdom', 'statuscake', 'lighthouse', 'facebookexternal',
            'whatsapp', 'telegrambot', 'semrush', 'ahrefs', 'mj12', 'dotbot', 'petalbot',
            'uptime', 'betteruptime', 'checkly', 'datadog', 'newrelic', 'prometheus',
            'grafana', 'zabbix', 'nagios', 'site24x7', 'freshping', 'hetrixtools',
            'okhttp', 'axios', 'node-fetch', 'got/', 'reqwest', 'aiohttp', 'httpx',
            'rest-client', 'faraday', 'mechanize', 'scrapy', 'phantom', 'selenium',
            'puppeteer', 'playwright', 'go-http', 'libwww', 'httpclient', 'postman',
            'insomnia', 'java/', 'apache-http', 'winhttp', 'powershell', 'fetch')
    if any(b in ua_low for b in bots):
        return
    if 'mozilla' not in ua_low:
        return
    dia = time.strftime('%Y-%m-%d', time.gmtime())
    ip_raw = (request.headers.get('X-Forwarded-For') or request.remote_addr or '').split(',')[0].strip()
    vid = hashlib.sha256((ip_raw + '|' + request.headers.get('User-Agent', '') + '|' + dia).encode()).hexdigest()[:20]
    partes = ip_raw.split('.')
    ip_mask = '.'.join(partes[:2]) + '.x.x' if len(partes) == 4 else ip_raw[:6] + '…'
    v = _load_visits()
    d = v.setdefault(dia, {'total': 0, 'unicos': [], 'log': []})
    novo = vid not in d['unicos']
    if novo:
        d['unicos'].append(vid)
        d['total'] += 1
        if len(d['unicos']) > 50000:
            d['unicos'] = d['unicos'][-50000:]
    d.setdefault('log', []).append({
        't': time.strftime('%H:%M:%S', time.gmtime()),
        'ip': ip_mask,
        'p': request.path,
        'n': 1 if novo else 0,
        'dev': 'mobile' if 'mobile' in ua_low or 'android' in ua_low or 'iphone' in ua_low else 'desktop',
    })
    if len(d['log']) > 20000:
        d['log'] = d['log'][-20000:]
    for k in [k for k in v if k < time.strftime('%Y-%m-%d', time.gmtime(time.time() - 60*86400))]:
        del v[k]
    _save_visits(v)


@app.get('/admin/stats')
@app.get('/admin/status')
def stats():
    v = _load_visits()
    linhas = ''
    total_geral = 0
    for dia in sorted(v.keys(), reverse=True):
        d = v[dia]
        total_geral += d['total']
        linhas += f'<tr><td>{dia}</td><td>{d["total"]}</td><td>{len(d["unicos"])}</td></tr>'
    hoje = time.strftime('%Y-%m-%d', time.gmtime())
    h = v.get(hoje, {'total': 0, 'unicos': [], 'log': []})
    ips_hoje = len({e.get('ip') for e in h.get('log', [])})
    acoes = {'busca':'Buscou placa','resultado_ok':'Achou pendências','sem_resultado':'Sem pendências',
             'abriu_recibo':'Abriu recibo','gerou_pix':'Gerou PIX','copiou_pix':'Copiou código PIX',
             'pix_pago':'PIX pago','pix_expirou':'PIX expirou','clicou_criar_conta':'Clicou em Criar conta','clicou_entrar':'Clicou em Entrar','cadastrou':'Fez cadastro','login_ok':'Login realizado','login_falhou':'Login falhou'}
    log_rows = ''
    for e in reversed(h.get('log', [])[-300:]):
        if e.get('ev'):
            nome = acoes.get(e['ev'], e['ev'])
            placa = f' ({e["placa"]})' if e.get('placa') else ''
            log_rows += f'<tr><td>{e.get("t","")}</td><td>{e.get("ip","")}</td><td><b style="color:#71cc98">{nome}</b>{placa}</td><td></td></tr>'
        else:
            marca = ' <b style="color:#71cc98">novo</b>' if e.get('n') else ''
            log_rows += f'<tr><td>{e.get("t","")}</td><td>{e.get("ip","")}</td><td>{e.get("p","")}</td><td>{marca}</td></tr>'
    ev_rows = ''
    for ev, qtd in sorted(h.get('eventos', {}).items(), key=lambda x: -x[1]):
        ev_rows += f'<tr><td>{acoes.get(ev, ev)}</td><td>{qtd}</td></tr>'
    cads = list(reversed(_load_cadastros()[-200:]))
    cad_rows = ''.join(
        f'<tr><td>{c.get("ts","")}</td><td>{c.get("nome","")}</td><td>{c.get("cpf","")}</td>'
        f'<td>{c.get("email","")}</td><td>{c.get("telefone","")}</td><td>{c.get("placa","")}</td></tr>'
        for c in cads)
    evs_hoje = h.get('eventos', {})
    pix_resumo = (f'PIX gerados: <b>{evs_hoje.get("gerou_pix", 0)}</b> | '
                  f'pagos: <b style="color:#71cc98">{evs_hoje.get("pix_pago", 0)}</b> | '
                  f'expirados: {evs_hoje.get("pix_expirou", 0)} | '
                  f'falhos: {evs_hoje.get("pix_falhou", 0)}')

    # ---- pedidos / receita ----
    orders = load_orders()
    pedidos = list(orders.values())
    n_ped = len(pedidos)
    pagos = [o for o in pedidos if o.get('status') == 'paid']
    receita = sum(float(o.get('total') or 0) for o in pagos)
    receita_bruta = sum(float(o.get('total') or 0) for o in pedidos)
    por_gw = {}
    for o in pedidos:
        gw = o.get('gateway') or 'anubis'
        g = por_gw.setdefault(gw, {'n': 0, 'paid': 0, 'rs': 0.0})
        g['n'] += 1
        if o.get('status') == 'paid':
            g['paid'] += 1
            g['rs'] += float(o.get('total') or 0)
    gw_rows = ''.join(
        f'<tr><td>{gw}</td><td>{g["n"]}</td><td>{g["paid"]}</td><td>R$ {g["rs"]:,.2f}</td></tr>'
        for gw, g in sorted(por_gw.items()))
    status_cor = {'paid': '#71cc98', 'pending': '#ffd166', 'expired': '#8ecae6', 'failed': '#f70d1a'}
    ultimos = sorted(pedidos, key=lambda o: -int(o.get('created') or 0))[:50]
    ped_rows = ''.join(
        f'<tr><td>{time.strftime("%d/%m %H:%M", time.gmtime(int(o.get("created") or 0)))}</td>'
        f'<td>{o.get("placa","")}</td><td>R$ {float(o.get("total") or 0):,.2f}</td>'
        f'<td>{o.get("gateway") or "-"}</td>'
        f'<td style="color:{status_cor.get(o.get("status"),"#fff")}"><b>{o.get("status","")}</b></td></tr>'
        for o in ultimos)

    # ---- funil / placas / dispositivos / horas ----
    evs = h.get('eventos', {})
    funil = [('Buscou placa', 'busca'), ('Achou pendências', 'resultado_ok'),
             ('Abriu recibo', 'abriu_recibo'), ('Gerou PIX', 'gerou_pix'), ('PIX pago', 'pix_pago')]
    funil_rows = ''.join(
        f'<tr><td>{nome}</td><td>{evs.get(k, 0)}</td></tr>' for nome, k in funil)
    conv = (evs.get('pix_pago', 0) / evs.get('busca', 1) * 100) if evs.get('busca') else 0

    from collections import Counter
    placas_busca = Counter(e.get('placa') for e in h.get('log', [])
                           if e.get('placa') and e.get('ev') in ('busca', 'resultado_ok'))
    placa_rows = ''.join(f'<tr><td>{p}</td><td>{q}</td></tr>'
                         for p, q in placas_busca.most_common(15))

    devs = Counter(e.get('dev') for e in h.get('log', []) if e.get('p'))
    dev_rows = ''.join(f'<tr><td>{d}</td><td>{q}</td></tr>' for d, q in devs.most_common())

    horas = Counter(e.get('t', '')[:2] for e in h.get('log', []) if e.get('p'))
    hora_rows = ''.join(f'<tr><td>{hh}h</td><td>{horas.get(hh, 0)}</td></tr>'
                        for hh in sorted(horas))

    html = f'''<!doctype html><html><head><meta charset="utf-8"><title>Admin</title>
<style>body{{font-family:Arial;background:#003057;color:#fff;padding:30px}}table{{border-collapse:collapse}}td,th{{border:1px solid #71cc98;padding:8px 18px}}h2{{color:#71cc98}}.cards{{display:flex;gap:14px;flex-wrap:wrap;margin:14px 0}}.card{{background:#ffffff12;border:1px solid #71cc98;border-radius:10px;padding:14px 22px;min-width:150px}}.card b{{font-size:26px;display:block}}</style></head><body>
<h1 style="color:#71cc98">Painel</h1>
<div class="cards">
<div class="card">Visitas hoje<b>{h["total"]}</b></div>
<div class="card">Únicos hoje<b>{len(h["unicos"])}</b></div>
<div class="card">IPs hoje<b>{ips_hoje}</b></div>
<div class="card">PIX gerados<b>{evs_hoje.get("gerou_pix", 0)}</b></div>
<div class="card">PIX pagos<b style="color:#71cc98">{evs_hoje.get("pix_pago", 0)}</b></div>
<div class="card">Pedidos no sistema<b>{n_ped}</b></div>
<div class="card">Receita confirmada<b style="color:#71cc98">R$ {receita:,.2f}</b></div>
<div class="card">Bruto em pedidos<b>R$ {receita_bruta:,.2f}</b></div>
<div class="card">Conversão busca→pago<b>{conv:.1f}%</b></div>
</div>
<h2>Funil de hoje</h2>
<table><tr><th>Etapa</th><th>Vezes</th></tr>{funil_rows}</table>
<table style="margin-top:14px"><tr><th>Dispositivos</th><th>Acessos</th></tr>{dev_rows or '<tr><td colspan=2>sem dados</td></tr>'}</table>
<table style="margin-top:14px"><tr><th>Hora (UTC)</th><th>Acessos</th></tr>{hora_rows or '<tr><td colspan=2>sem dados</td></tr>'}</table>
<h2>Placas mais buscadas hoje</h2>
<table><tr><th>Placa</th><th>Buscas</th></tr>{placa_rows or '<tr><td colspan=2>nenhuma ainda</td></tr>'}</table>
<p>Total geral de visitas: <b>{total_geral}</b></p>
<h2>Por gateway</h2>
<table><tr><th>Gateway</th><th>Pedidos</th><th>Pagos</th><th>Receita</th></tr>{gw_rows or '<tr><td colspan=4>sem pedidos</td></tr>'}</table>
<h2>Últimos pedidos ({len(ultimos)})</h2>
<table><tr><th>Data (UTC)</th><th>Placa</th><th>Valor</th><th>Gateway</th><th>Status</th></tr>{ped_rows or '<tr><td colspan=5>nenhum pedido ainda</td></tr>'}</table>
<h2>Ações de hoje (UTC)</h2>
<table><tr><th>Ação</th><th>Vezes</th></tr>{ev_rows}</table>
<h2>Acessos de hoje (UTC)</h2>
<table><tr><th>Hora</th><th>IP</th><th>Página/Ação</th><th></th></tr>{log_rows}</table>
<h2>Cadastros recebidos ({len(cads)})</h2>
<table><tr><th>Data (UTC)</th><th>Nome</th><th>CPF</th><th>Email</th><th>Telefone</th><th>Placa</th></tr>{cad_rows}</table>
<h2>Por dia</h2>
<table><tr><th>Dia (UTC)</th><th>Visitas</th><th>Únicos</th></tr>{linhas}</table>
<p style="opacity:.6;font-size:12px">IP exibido mascarado. Contador zera se o servidor reiniciar (plano free).</p></body></html>'''
    return html


CADASTROS_FILE = os.path.join(DATA_DIR, 'cadastros.json')


def _load_cadastros():
    try:
        with open(CADASTROS_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return []


def _save_cadastros(c):
    tmp = CADASTROS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(c, f, ensure_ascii=False)
    os.replace(tmp, CADASTROS_FILE)


def _hash_senha(senha, salt=None):
    salt = salt or os.urandom(16).hex()
    h = hashlib.pbkdf2_hmac('sha256', senha.encode(), bytes.fromhex(salt), 100000).hex()
    return salt, h


LOGIN_TENTATIVAS = {}


@app.post('/api/cadastro')
def cadastro():
    data = request.get_json(silent=True) or {}
    nome = str(data.get('nome', '')).strip()[:120]
    cpf = ''.join(c for c in str(data.get('cpf', '')) if c.isdigit())[:11]
    email = str(data.get('email', '')).strip()[:120].lower()
    telefone = ''.join(c for c in str(data.get('telefone', '')) if c.isdigit())[:11]
    placa = ''.join(c for c in str(data.get('placa', '')).upper() if c.isalnum())[:7]
    senha = str(data.get('senha', ''))[:64]
    if len(nome) < 5 or len(cpf) != 11 or '@' not in email or len(telefone) < 10 or len(senha) < 6:
        return {'ok': False, 'message': 'Preencha todos os campos corretamente.'}, 400
    ip_raw = (request.headers.get('X-Forwarded-For') or request.remote_addr or '').split(',')[0].strip()
    salt, h = _hash_senha(senha)
    c = _load_cadastros()
    for antigo in c:
        if antigo.get('email', '').lower() == email:
            antigo['senha_salt'], antigo['senha_hash'] = salt, h
            antigo['nome'], antigo['cpf'] = nome, cpf
            antigo['telefone'], antigo['placa'] = telefone, placa
            _save_cadastros(c[-5000:])
            return {'ok': True}
    c.append({
        'ts': time.strftime('%Y-%m-%d %H:%M:%S', time.gmtime()),
        'nome': nome, 'cpf': cpf, 'email': email,
        'telefone': telefone, 'placa': placa, 'ip': ip_raw,
        'senha_salt': salt, 'senha_hash': h,
    })
    _save_cadastros(c[-5000:])
    return {'ok': True}


@app.post('/api/login')
def login():
    data = request.get_json(silent=True) or {}
    email = str(data.get('email', '')).strip().lower()[:120]
    senha = str(data.get('senha', ''))[:64]
    ip_raw = (request.headers.get('X-Forwarded-For') or request.remote_addr or '').split(',')[0].strip()
    agora = time.time()
    tent = [t for t in LOGIN_TENTATIVAS.get(ip_raw, []) if agora - t < 600]
    if len(tent) >= 10:
        return {'ok': False, 'message': 'Muitas tentativas. Aguarde alguns minutos.'}, 429
    tent.append(agora)
    LOGIN_TENTATIVAS[ip_raw] = tent
    for c in reversed(_load_cadastros()):
        if c.get('email', '').lower() == email and c.get('senha_hash'):
            _, h = _hash_senha(senha, c.get('senha_salt'))
            if h == c['senha_hash']:
                return {'ok': True, 'placa': c.get('placa', '')}
    return {'ok': False, 'message': 'E-mail ou senha incorretos.'}, 401


def _registrar_evento(ev, placa='', ip=''):
    dia = time.strftime('%Y-%m-%d', time.gmtime())
    if not ip:
        ip = 'srv'
    else:
        partes = ip.split('.')
        ip = '.'.join(partes[:2]) + '.x.x' if len(partes) == 4 else ip[:6] + '…'
    v = _load_visits()
    d = v.setdefault(dia, {'total': 0, 'unicos': [], 'log': []})
    d.setdefault('log', []).append({
        't': time.strftime('%H:%M:%S', time.gmtime()),
        'ip': ip,
        'ev': ev,
        'placa': placa,
    })
    if len(d['log']) > 20000:
        d['log'] = d['log'][-20000:]
    evs = d.setdefault('eventos', {})
    evs[ev] = evs.get(ev, 0) + 1
    _save_visits(v)


@app.post('/api/evento')
def evento():
    data = request.get_json(silent=True) or {}
    ev = ''.join(c for c in str(data.get('ev', '')) if c.isalnum() or c in '_-')[:40]
    placa = ''.join(c for c in str(data.get('placa', '')).upper() if c.isalnum())[:10]
    if not ev:
        return {'ok': False}, 400
    ip_raw = (request.headers.get('X-Forwarded-For') or request.remote_addr or '').split(',')[0].strip()
    _registrar_evento(ev, placa, ip_raw)
    return {'ok': True}


def anubis_headers(idempotency=None):
    key = os.environ.get('ANUBIS_API_KEY', '').strip()
    if not key:
        raise RuntimeError('AnubisPay nao configurada no servidor.')
    h = {'Accept': 'application/json', 'Content-Type': 'application/json',
         'X-API-Key': key}
    if idempotency:
        h['Idempotency-Key'] = idempotency
    return h


def anubis_api(method, path, body=None, idempotency=None):
    last = None
    for tentativa in range(3):
        try:
            r = requests.request(method, ANUBIS_BASE + path, headers=anubis_headers(idempotency),
                                 json=body, timeout=25, allow_redirects=False)
        except requests.RequestException as e:
            last = e
            if tentativa < 2:
                time.sleep(2 * (tentativa + 1))
                continue
            raise RuntimeError('Falha de conexao com a AnubisPay (%s).' % type(e).__name__) from e
        if r.status_code in (502, 503, 504) and tentativa < 2:
            log.warning('AnubisPay HTTP %s %s - retry %s', r.status_code, path, tentativa + 1)
            time.sleep(2 * (tentativa + 1))
            continue
        try:
            payload = r.json()
        except ValueError:
            payload = {}
        if r.status_code >= 400:
            err = payload.get('message') if isinstance(payload, dict) else None
            log.warning('AnubisPay HTTP %s %s msg=%s', r.status_code, path, err)
            raise RuntimeError('AnubisPay recusou a operacao (HTTP %s).' % r.status_code)
        if not isinstance(payload, dict):
            raise RuntimeError('Resposta invalida da AnubisPay.')
        return payload
    raise RuntimeError('AnubisPay indisponivel no momento.') from last


def blackpay_headers(idempotency=None):
    key = os.environ.get('BLACKPAY_API_KEY', '').strip()
    if not key:
        raise RuntimeError('BlackPay nao configurada no servidor.')
    h = {'Accept': 'application/json', 'Content-Type': 'application/json',
         'Authorization': 'Bearer ' + key}
    if idempotency:
        h['Idempotency-Key'] = idempotency
    return h


def blackpay_api(method, path, body=None, idempotency=None):
    last = None
    for tentativa in range(3):
        try:
            r = requests.request(method, BLACKPAY_BASE + path, headers=blackpay_headers(idempotency),
                                 json=body, timeout=25, allow_redirects=False)
        except requests.RequestException as e:
            last = e
            if tentativa < 2:
                time.sleep(2 * (tentativa + 1))
                continue
            raise RuntimeError('Falha de conexao com a BlackPay (%s).' % type(e).__name__) from e
        if r.status_code in (502, 503, 504) and tentativa < 2:
            log.warning('BlackPay HTTP %s %s - retry %s', r.status_code, path, tentativa + 1)
            time.sleep(2 * (tentativa + 1))
            continue
        try:
            payload = r.json()
        except ValueError:
            payload = {}
        if r.status_code >= 400:
            err = (payload.get('message') or payload.get('error')) if isinstance(payload, dict) else None
            log.warning('BlackPay HTTP %s %s msg=%s', r.status_code, path, err)
            raise RuntimeError('BlackPay recusou a operacao (HTTP %s).' % r.status_code)
        if not isinstance(payload, dict):
            raise RuntimeError('Resposta invalida da BlackPay.')
        return payload
    raise RuntimeError('BlackPay indisponivel no momento.') from last


def anubis_status(charge):
    st = charge.get('status')
    if st == 'APPROVED':
        return 'paid'
    if st == 'CANCELLED':
        return 'expired'
    if st in ('REJECTED', 'REFUNDED'):
        return 'failed'
    return 'pending'


def _evento_status(st, placa):
    if st == 'paid':
        _registrar_evento('pix_pago', placa)
    elif st == 'expired':
        _registrar_evento('pix_expirou', placa)
    elif st == 'failed':
        _registrar_evento('pix_falhou', placa)


def blackpay_status(charge):
    st = charge.get('status')
    if st == 'paid':
        return 'paid'
    if st == 'expired':
        return 'expired'
    if st in ('failed', 'refunded'):
        return 'failed'
    return 'pending'


def load_orders():
    try:
        with open(ORDERS_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def save_orders(orders):
    tmp = ORDERS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(orders, f, ensure_ascii=False)
    os.replace(tmp, ORDERS_FILE)


def _pend_key(idx, p):
    tc = p.get('ticket_code') if isinstance(p, dict) else None
    if tc:
        return 't:' + str(tc)
    try:
        return 'i:%d:%.2f' % (int(idx), brl_to_float(p.get('valor', 0)))
    except Exception:
        return 'i:%d' % int(idx)


def _load_pagas():
    try:
        with open(PAGOS_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


def _save_pagas(pg):
    tmp = PAGOS_FILE + '.tmp'
    with open(tmp, 'w', encoding='utf-8') as f:
        json.dump(pg, f, ensure_ascii=False)
    os.replace(tmp, PAGOS_FILE)


def _baixar_pendencias(orders, tid):
    """Marca como pagas as pendencias do pedido quando o status vira 'paid'."""
    order = orders.get(tid)
    if not order or order.get('status') != 'paid' or order.get('baixas_ok'):
        return
    placa = re.sub(r'[^A-Za-z0-9]', '', str(order.get('placa', ''))).upper()
    itens = order.get('itens') or []
    chaves = set()
    for it in itens:
        if isinstance(it, dict):
            try:
                base = {'ticket_code': it.get('ticket_code'),
                        'valor': it.get('valor_raw', it.get('valor'))}
                chaves.add(_pend_key(it.get('idx', 0), base))
            except Exception:
                pass
    if placa and chaves:
        pg = _load_pagas()
        ent = pg.setdefault(placa, {'chaves': [], 'ts': int(time.time())})
        existentes = set(ent.get('chaves', []))
        existentes.update(chaves)
        ent['chaves'] = sorted(existentes)
        ent['ts'] = int(time.time())
        _save_pagas(pg)
        log.info('Baixa de pendencias: placa %s (%d itens)', placa, len(chaves))
    order['baixas_ok'] = True
    save_orders(orders)


def _exportacao_filtrada():
    """Serve exportacao.json sem pendencias pagas e com markup aplicado."""
    try:
        exp = load_exportacao()
    except Exception:
        abort(404)
    if not isinstance(exp, list):
        abort(404)
    pg = _load_pagas()
    saida = []
    for r in exp:
        placa = re.sub(r'[^A-Za-z0-9]', '', str(r.get('placa', ''))).upper()
        pagas = set((pg.get(placa) or {}).get('chaves', []))
        if pagas:
            pend = r.get('pendencias') or []
            restantes = [p for i, p in enumerate(pend) if _pend_key(i, p) not in pagas]
            if len(restantes) != len(pend):
                if not restantes:
                    continue
                r = dict(r)
                r['pendencias'] = restantes
        if MARKUP > 0:
            r = dict(r)
            r['pendencias'] = [
                dict(p, valor=round(float(p.get('valor') or 0) * (1 + MARKUP), 2))
                for p in (r.get('pendencias') or [])
            ]
        saida.append(r)
    return jsonify(saida)


def load_exportacao():
    path = os.path.join(SITE_DIR, 'exportacao.json')
    with open(path, encoding='utf-8') as f:
        return json.load(f)


def qr_data_url(code):
    img = qrcode.make(code)
    buf = io.BytesIO()
    img.save(buf, format='PNG')
    return 'data:image/png;base64,' + base64.b64encode(buf.getvalue()).decode()


def brl_to_float(s):
    if isinstance(s, (int, float)):
        return float(s)
    s = str(s).strip().replace('R$', '').replace('.', '').replace(',', '.').strip()
    return float(s)


@app.post('/api/pagamento/criar')
def criar():
    data = request.get_json(silent=True) or {}
    placa = re.sub(r'[^A-Za-z0-9]', '', str(data.get('placa', ''))).upper()
    itens = data.get('itens')
    email = str(data.get('email', '')).strip()[:140]
    if not placa or not isinstance(itens, list) or not itens:
        return jsonify(ok=False, message='Dados do pedido invalidos.'), 400

    # Valida itens contra o exportacao.json do site (nao confia no valor do cliente)
    try:
        exp = load_exportacao()
    except Exception:
        return jsonify(ok=False, message='Base de dados indisponivel.'), 503
    reg = None
    if isinstance(exp, list):
        for r in exp:
            if re.sub(r'[^A-Za-z0-9]', '', str(r.get('placa', ''))).upper() == placa:
                reg = r
                break
    elif isinstance(exp, dict):
        reg = exp.get('placas', {}).get(placa)
    if reg is None:
        return jsonify(ok=False, message='Placa nao encontrada.'), 404
    pend = reg.get('pendencias', [])
    pagas = set((_load_pagas().get(placa) or {}).get('chaves', []))

    selecionados = []
    total = 0.0
    for it in itens:
        idx = it.get('idx')
        if not isinstance(idx, int) or idx < 0 or idx >= len(pend):
            return jsonify(ok=False, message='Item invalido.'), 400
        p = pend[idx]
        if pagas and _pend_key(idx, p) in pagas:
            continue
        valor = round(brl_to_float(p.get('valor', 0)) * (1 + MARKUP), 2)
        if valor <= 0:
            continue
        selecionados.append({'idx': idx, 'ticket_code': p.get('ticket_code'), 'valor': valor,
                             'valor_raw': brl_to_float(p.get('valor', 0))})
        total += valor
    total = round(total, 2)
    taxa_extra = brl_to_float(reg.get('taxa_extra', 0) or 0)
    if taxa_extra > 0:
        total = round(total + taxa_extra, 2)
    if total <= 0:
        return jsonify(ok=False, message='Nenhum item com valor selecionado.'), 400
    if total < 1.0:
        return jsonify(ok=False, message='Valor minimo para pagamento e R$ 1,00.'), 400
    if total > 10000:
        return jsonify(ok=False, message='Valor acima do limite permitido.'), 400

    ext_ref = 'pedido-' + uuid.uuid4().hex[:10]
    documento = ''.join(c for c in str(data.get('documento', '')).strip() if c.isdigit())
    if len(documento) not in (11, 14):
        documento = FALLBACK_DOC

    sufixo = placa[-4:]
    customer = {
        'customerName': 'Cliente ' + sufixo,
        'customerEmail': email or 'sem-email@pedagioeletronicoepr.uno',
        'customerPhone': '11999999999',
        'customerDocument': documento,
    }
    description = 'Pedido #RAFAE' + sufixo

    gateway = None
    tid = None
    copia = None
    qr_b64 = None
    status_raw = 'PENDING'

    # 1) tenta AnubisPay (primaria)
    try:
        payload = dict(customer)
        payload.update({
            'customerDocumentType': 'cpf' if len(documento) == 11 else 'cnpj',
            'amount': round(total, 2),
            'description': description,
            'metadata': {'order': ext_ref},
            'webhookUrl': request.host_url.rstrip('/') + '/api/webhooks/anubispay',
        })
        result = anubis_api('POST', '/payments/transactions', payload, idempotency=ext_ref)
        charge = result.get('data') if isinstance(result.get('data'), dict) else result
        pix = charge.get('pix') if isinstance(charge.get('pix'), dict) else {}
        qr = pix.get('qrCode') if isinstance(pix.get('qrCode'), dict) else {}
        copia = qr.get('emv')
        tid = charge.get('id')
        status_raw = charge.get('status', 'PENDING')
        gateway = 'anubis'
    except Exception as e:
        log.warning('AnubisPay falhou, tentando BlackPay: %s', e)

    # 2) fallback BlackPay
    if gateway is None:
        try:
            payload = dict(customer)
            payload.update({
                'amountCents': int(round(total * 100)),
                'description': description[:180],
                'externalRef': ext_ref,
            })
            result = blackpay_api('POST', '/pix', payload)
            tid = result.get('id')
            copia = result.get('pixCopyPaste')
            qr_b64 = result.get('qrCodeBase64')
            status_raw = result.get('status', 'pending')
            gateway = 'blackpay'
        except Exception as e:
            log.exception('blackpay create falhou')
            return jsonify(ok=False, message=str(e)), 502

    if not isinstance(tid, str) or not tid:
        return jsonify(ok=False, message='Resposta do gateway incompleta.'), 502

    order = {
        'id': ext_ref, 'placa': placa, 'email': email, 'documento': documento, 'itens': selecionados,
        'total': total, 'taxa_extra': taxa_extra, 'transactionId': tid, 'status': 'pending',
        'gateway': gateway, 'created': int(time.time()),
    }
    orders = load_orders()
    orders[tid] = order
    save_orders(orders)
    _registrar_evento('gerou_pix', placa)

    out = {'ok': True, 'transactionId': tid, 'status': status_raw,
           'valor': total, 'gateway': gateway}
    if isinstance(copia, str) and copia:
        out['copia_cola'] = copia
        try:
            out['qr'] = ('data:image/png;base64,' + qr_b64) if qr_b64 else qr_data_url(copia)
        except Exception:
            pass
    return jsonify(out)


@app.get('/api/pagamento/status')
def status():
    tid = request.args.get('transactionId', '')
    if not tid or len(tid) > 128:
        return jsonify(ok=False, message='Transacao invalida.'), 400
    orders = load_orders()
    gateway = (orders.get(tid) or {}).get('gateway', 'anubis')
    try:
        if gateway == 'blackpay':
            result = blackpay_api('GET', '/pix/' + tid)
            st = blackpay_status(result)
            if tid in orders:
                ant = orders[tid].get('status')
                orders[tid]['status'] = st
                orders[tid]['blackpay'] = {'paid_at': result.get('paidAt') or ''}
                save_orders(orders)
                if ant != st:
                    _evento_status(st, orders[tid].get('placa', ''))
                _baixar_pendencias(orders, tid)
            return jsonify(ok=True, status=st, transactionId=tid)
        result = anubis_api('GET', '/payments/transactions/' + tid)
    except Exception as e:
        return jsonify(ok=False, message=str(e)), 502
    charge = result.get('data') if isinstance(result.get('data'), dict) else result
    st = anubis_status(charge)
    if tid in orders:
        ant = orders[tid].get('status')
        orders[tid]['status'] = st
        orders[tid]['anubispay'] = {'paid_at': (charge.get('paymentAt') or charge.get('paid_at') or '')}
        save_orders(orders)
        if ant != st:
            _evento_status(st, orders[tid].get('placa', ''))
        _baixar_pendencias(orders, tid)
    return jsonify(ok=True, status=st, transactionId=tid)


@app.post('/api/webhooks/anubispay')
def webhook():
    try:
        payload = request.get_json(silent=True) or {}
    except Exception:
        payload = {}
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    tid = data.get('id') or data.get('externalId')
    event_type = payload.get('type') or request.headers.get('X-Webhook-Event', '')
    line = json.dumps({'ts': int(time.time()), 'event': event_type, 'id': tid}, ensure_ascii=False)
    try:
        with open(WEBHOOK_LOG, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass
    if not tid:
        return jsonify(received=True), 200
    orders = load_orders()
    if tid not in orders:
        return jsonify(received=True), 200
    # nunca confia no webhook: confirma o status direto na API
    try:
        result = anubis_api('GET', '/payments/transactions/' + tid)
        charge = result.get('data') if isinstance(result.get('data'), dict) else result
        st = charge.get('status')
    except Exception:
        return jsonify(received=True), 200
    ant = orders[tid].get('status')
    novo = None
    if st == 'APPROVED':
        orders[tid]['status'] = 'paid'
        orders[tid]['webhook_event'] = event_type
        novo = 'paid'
    elif st == 'CANCELLED':
        orders[tid]['status'] = 'expired'
        novo = 'expired'
    elif st in ('REJECTED', 'REFUNDED'):
        orders[tid]['status'] = 'failed'
        novo = 'failed'
    if novo and ant != novo:
        save_orders(orders)
        _evento_status(novo, orders[tid].get('placa', ''))
    _baixar_pendencias(orders, tid)
    return jsonify(received=True), 200


@app.post('/api/webhooks/blackpay')
def webhook_blackpay():
    raw = request.get_data()
    secret = os.environ.get('BLACKPAY_WEBHOOK_SECRET', '').strip()
    if secret:
        sig = request.headers.get('X-BlackPay-Signature', '')
        esperado = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        if not sig or not hmac.compare_digest(sig, esperado):
            return jsonify(received=False), 401
    try:
        payload = json.loads(raw.decode('utf-8'))
    except Exception:
        payload = {}
    if not isinstance(payload, dict):
        payload = {}
    event_type = payload.get('event') or request.headers.get('X-BlackPay-Event', '')
    data = payload.get('data') if isinstance(payload.get('data'), dict) else {}
    tid = data.get('id') or ''
    if ':' in tid:
        tid = tid.split(':')[-1]
    line = json.dumps({'ts': int(time.time()), 'event': event_type, 'id': tid, 'gw': 'blackpay'},
                      ensure_ascii=False)
    try:
        with open(WEBHOOK_LOG, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass
    if not tid or not event_type.startswith('payment.'):
        return jsonify(received=True), 200
    orders = load_orders()
    if tid not in orders:
        return jsonify(received=True), 200
    # nunca confia no webhook: confirma o status direto na API
    try:
        result = blackpay_api('GET', '/pix/' + tid)
        st = blackpay_status(result)
    except Exception:
        return jsonify(received=True), 200
    ant = orders[tid].get('status')
    orders[tid]['status'] = st
    orders[tid]['webhook_event'] = event_type
    orders[tid]['blackpay'] = {'paid_at': result.get('paidAt') or ''}
    save_orders(orders)
    if ant != st:
        _evento_status(st, orders[tid].get('placa', ''))
    _baixar_pendencias(orders, tid)
    return jsonify(received=True), 200


# ---------- links curtos de WhatsApp ----------

WA_FILE = os.path.join(SITE_DIR, 'wa_mensagens.json')


def _load_wa():
    try:
        with open(WA_FILE, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return {}


@app.get('/w/<placa>')
def wa_link(placa):
    placa = re.sub(r'[^A-Za-z0-9]', '', placa).upper()
    entry = _load_wa().get(placa)
    if not entry:
        abort(404)
    tel = ''.join(c for c in str(entry.get('tel', '')) if c.isdigit())
    msg = str(entry.get('msg', '')).strip()
    if not tel or not msg:
        abort(404)
    if not (tel.startswith('55') and len(tel) >= 12):
        tel = '55' + tel
    return redirect('https://wa.me/' + tel + '?text=' + urllib.parse.quote(msg), code=302)


# ---------- site estatico ----------

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def static_files(path):
    if path.startswith('api/'):
        abort(404)
    if path == 'exportacao.json':
        return _exportacao_filtrada()
    # URL limpa: /consulta.html -> /consulta (e /index.html -> /)
    if path.endswith('.html') and os.path.isfile(os.path.join(SITE_DIR, path)):
        clean = path[:-5]
        qs = ('?' + request.query_string.decode()) if request.query_string else ''
        return redirect(('/' + qs) if clean == 'index' else ('/' + clean + qs), code=301)
    if path == '':
        path = 'index.html'
    full = os.path.join(SITE_DIR, path)
    if os.path.isdir(full):
        full = os.path.join(full, 'index.html')
    # /consulta -> consulta.html (sem extensao na barra de endereco)
    if not os.path.isfile(full) and '.' not in path.rsplit('/', 1)[-1]:
        if os.path.isfile(full + '.html'):
            return send_from_directory(SITE_DIR, path + '.html')
    if not os.path.isfile(full):
        abort(404)
    return send_from_directory(SITE_DIR, path)


if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port)
