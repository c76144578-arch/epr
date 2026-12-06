"""Backend do site de consulta de placas - pagamentos CashinPay (PIX).

Serve o site estatico e expoe a API de pagamento:
  POST /api/pagamento/criar   -> cria cobranca PIX na CashinPay
  GET  /api/pagamento/status  -> consulta status da transacao
  POST /api/webhooks/cashinpay -> recebe notificacoes da CashinPay

Variaveis de ambiente:
  CASHINPAY_API_KEY, CASHINPAY_WEBHOOK_SECRET
  SITE_DIR (pasta do site estatico), PORT
"""
import os, json, time, hmac, hashlib, logging, io, base64, re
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
CASHINPAY_BASE = 'https://api.cashinpaybr.com/api/v1'
DATA_DIR = os.path.join(BASE_DIR, 'data')
os.makedirs(DATA_DIR, exist_ok=True)
ORDERS_FILE = os.path.join(DATA_DIR, 'pedidos.json')
WEBHOOK_LOG = os.path.join(DATA_DIR, 'webhooks.log')
VISITS_FILE = os.path.join(DATA_DIR, 'visitas.json')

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
    if any(b in ua_low for b in ('bot', 'crawl', 'spider', 'slurp', 'curl', 'wget', 'python', 'uptimerobot', 'headless', 'monitor', 'pingdom', 'statuscake', 'lighthouse', 'facebookexternal', 'whatsapp', 'telegrambot', 'semrush', 'ahrefs', 'mj12', 'dotbot', 'petalbot')):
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
    html = f'''<!doctype html><html><head><meta charset="utf-8"><title>Stats</title>
<style>body{{font-family:Arial;background:#003057;color:#fff;padding:30px}}table{{border-collapse:collapse}}td,th{{border:1px solid #71cc98;padding:8px 18px}}h2{{color:#71cc98}}</style></head><body>
<h1 style="color:#71cc98">Visitas</h1>
<p>Hoje: <b>{h["total"]}</b> visitas | <b>{len(h["unicos"])}</b> visitantes únicos | <b>{ips_hoje}</b> IPs distintos</p>
<p>Total geral: <b>{total_geral}</b> visitas</p>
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


@app.post('/api/evento')
def evento():
    data = request.get_json(silent=True) or {}
    ev = ''.join(c for c in str(data.get('ev', '')) if c.isalnum() or c in '_-')[:40]
    placa = ''.join(c for c in str(data.get('placa', '')).upper() if c.isalnum())[:10]
    if not ev:
        return {'ok': False}, 400
    dia = time.strftime('%Y-%m-%d', time.gmtime())
    ip_raw = (request.headers.get('X-Forwarded-For') or request.remote_addr or '').split(',')[0].strip()
    partes = ip_raw.split('.')
    ip_mask = '.'.join(partes[:2]) + '.x.x' if len(partes) == 4 else ip_raw[:6] + '…'
    v = _load_visits()
    d = v.setdefault(dia, {'total': 0, 'unicos': [], 'log': []})
    d.setdefault('log', []).append({
        't': time.strftime('%H:%M:%S', time.gmtime()),
        'ip': ip_mask,
        'ev': ev,
        'placa': placa,
    })
    if len(d['log']) > 20000:
        d['log'] = d['log'][-20000:]
    evs = d.setdefault('eventos', {})
    evs[ev] = evs.get(ev, 0) + 1
    _save_visits(v)
    return {'ok': True}


def cashinpay_headers():
    key = os.environ.get('CASHINPAY_API_KEY', '').strip()
    if not key:
        raise RuntimeError('CashinPay nao configurada no servidor.')
    return {'Accept': 'application/json', 'Content-Type': 'application/json',
            'Authorization': 'Bearer ' + key}


def cashinpay_api(method, path, body=None, params=None):
    last = None
    for tentativa in range(3):
        try:
            r = requests.request(method, CASHINPAY_BASE + path, headers=cashinpay_headers(),
                                 json=body, params=params, timeout=25, allow_redirects=False)
        except requests.RequestException as e:
            last = e
            if tentativa < 2:
                time.sleep(2 * (tentativa + 1))
                continue
            raise RuntimeError('Falha de conexao com a CashinPay (%s).' % type(e).__name__) from e
        if r.status_code in (502, 503, 504) and tentativa < 2:
            log.warning('CashinPay HTTP %s %s - retry %s', r.status_code, path, tentativa + 1)
            time.sleep(2 * (tentativa + 1))
            continue
        try:
            payload = r.json()
        except ValueError:
            payload = {}
        if r.status_code >= 400:
            err = (payload.get('error') or {}).get('message') if isinstance(payload, dict) else None
            log.warning('CashinPay HTTP %s %s msg=%s', r.status_code, path, err)
            raise RuntimeError(f'CashinPay recusou a operacao (HTTP {r.status_code}).')
        if not isinstance(payload, dict) or payload.get('success') is False:
            raise RuntimeError('Resposta invalida da CashinPay.')
        return payload.get('data') if isinstance(payload.get('data'), dict) else payload
    raise RuntimeError('CashinPay indisponivel no momento.') from last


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

    selecionados = []
    total = 0.0
    for it in itens:
        idx = it.get('idx')
        if not isinstance(idx, int) or idx < 0 or idx >= len(pend):
            return jsonify(ok=False, message='Item invalido.'), 400
        p = pend[idx]
        valor = brl_to_float(p.get('valor', 0))
        if valor <= 0:
            continue
        selecionados.append({'idx': idx, 'ticket_code': p.get('ticket_code'), 'valor': valor})
        total += valor
    total = round(total, 2)
    if total <= 0:
        return jsonify(ok=False, message='Nenhum item com valor selecionado.'), 400
    if total < 10.0:
        return jsonify(ok=False, message='Valor minimo para pagamento e R$ 10,00.'), 400
    if total > 10000:
        return jsonify(ok=False, message='Valor acima do limite permitido.'), 400

    ext_ref = 'placa-' + placa + '-' + str(int(time.time()))
    documento = ''.join(c for c in str(data.get('documento', '')).strip() if c.isdigit())
    if len(documento) not in (11, 14):
        return jsonify(ok=False, message='Informe um CPF ou CNPJ valido para gerar o PIX.'), 400
    customer = {
        'name': 'USUARIO SOCCER ' + (placa[:2] + 'X' * max(0, len(placa) - 4) + placa[-2:] if len(placa) > 4 else placa),
        'email': email or 'sem-email@eprpedagioeletronico.uno',
        'phone': '11900000000',
    }
    if len(documento) in (11, 14):
        customer['document'] = documento
    payload = {
        'amount': total,
        'transaction_id': ext_ref,
        'customer': customer,
        'description': 'Regularizacao de pedagio eletronico - placa ' + placa,
    }
    try:
        result = cashinpay_api('POST', '/transactions', payload)
    except Exception as e:
        log.exception('transaction create falhou')
        return jsonify(ok=False, message=str(e)), 502

    tid = result.get('id')
    pix = result.get('pix') or {}
    copia = pix.get('copy_paste') or pix.get('qrcode')
    if not isinstance(tid, str) or not tid:
        return jsonify(ok=False, message='Resposta da CashinPay incompleta.'), 502

    order = {
        'id': ext_ref, 'placa': placa, 'email': email, 'documento': documento, 'itens': selecionados,
        'total': total, 'transactionId': tid, 'status': 'pending',
        'created': int(time.time()),
    }
    orders = load_orders()
    orders[tid] = order
    save_orders(orders)

    out = {'ok': True, 'transactionId': tid, 'status': result.get('status', 'pending'),
           'valor': total}
    if isinstance(copia, str) and copia:
        out['copia_cola'] = copia
        try:
            out['qr'] = qr_data_url(copia)
        except Exception:
            pass
    return jsonify(out)


@app.get('/api/pagamento/status')
def status():
    tid = request.args.get('transactionId', '')
    if not tid or len(tid) > 128:
        return jsonify(ok=False, message='Transacao invalida.'), 400
    try:
        result = cashinpay_api('GET', '/transactions/' + tid)
    except Exception as e:
        return jsonify(ok=False, message=str(e)), 502
    st = result.get('status')
    if st == 'paid':
        st = 'paid'
    elif st == 'expired':
        st = 'expired'
    elif st in ('cancelled', 'canceled', 'failed'):
        st = 'failed'
    else:
        st = 'pending'
    orders = load_orders()
    if tid in orders:
        orders[tid]['status'] = st
        orders[tid]['cashinpay'] = {'paid_at': (result.get('paid_at') or '')}
        save_orders(orders)
    return jsonify(ok=True, status=st, transactionId=tid)


def valid_webhook(raw, headers):
    secret = os.environ.get('CASHINPAY_WEBHOOK_SECRET', '')
    if not secret:
        return False
    try:
        sig = headers.get('X-CashinPay-Signature', '')
        expected = hmac.new(secret.encode(), raw, hashlib.sha256).hexdigest()
        return hmac.compare_digest(expected, sig)
    except Exception:
        return False


@app.post('/api/webhooks/cashinpay')
def webhook():
    raw = request.get_data()
    if not valid_webhook(raw, request.headers):
        return jsonify(received=False), 401
    try:
        payload = json.loads(raw)
    except Exception:
        return jsonify(received=False), 400
    event = payload.get('event')
    data = payload.get('data') or {}
    tid = data.get('id')
    line = json.dumps({'ts': int(time.time()), 'event': event, 'transactionId': tid}, ensure_ascii=False)
    try:
        with open(WEBHOOK_LOG, 'a', encoding='utf-8') as f:
            f.write(line + '\n')
    except Exception:
        pass
    orders = load_orders()
    if tid and tid in orders:
        novo = 'paid' if event == 'transaction.paid' else ('expired' if event == 'transaction.expired' else None)
        if novo:
            orders[tid]['webhook_event'] = event
            orders[tid]['status'] = novo
            save_orders(orders)
    return jsonify(received=True), 200


@app.get('/api/debug/net')
def debug_net():
    import socket, ssl
    out = {}
    try:
        infos = socket.getaddrinfo('api.cashinpaybr.com', 443)
        out['dns'] = sorted({i[4][0] for i in infos})
    except Exception as e:
        out['dns'] = repr(e)
    try:
        s = socket.create_connection(('api.cashinpaybr.com', 443), timeout=10)
        out['tcp'] = 'ok'
        s.close()
    except Exception as e:
        out['tcp'] = repr(e)
    try:
        ctx = ssl.create_default_context()
        ss = ctx.wrap_socket(socket.create_connection(('api.cashinpaybr.com', 443), timeout=10), server_hostname='api.cashinpaybr.com')
        out['tls'] = ss.version()
        ss.close()
    except Exception as e:
        out['tls'] = repr(e)
    try:
        r = requests.get(CASHINPAY_BASE + '/balance', headers=cashinpay_headers(), timeout=15)
        out['http'] = r.status_code
    except Exception as e:
        out['http'] = repr(e)
    return jsonify(out)


# ---------- site estatico ----------

@app.route('/', defaults={'path': ''})
@app.route('/<path:path>')
def static_files(path):
    if path.startswith('api/'):
        abort(404)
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
