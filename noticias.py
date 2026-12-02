# -*- coding: utf-8 -*-
"""Noticias verificadas por empresa (aba Prospect).

Regra: so devolve uma noticia quando
  1) o TITULO cita o nome da empresa (frase completa, sem sufixos como Ltda/S.A.), e
  2) o titulo trata de movimento de negocio util para prospeccao (expansao, obra, investimento,
     novo centro/planta, contratacao, automacao, logistica...), e
  3) nao e policial/obituario/esporte/promocao, e
  4) e recente (padrao: 180 dias).
Nomes curtos ou genericos (uma palavra comum, menos de 5 letras uteis) nao sao consultados: a chance de
homonimo e alta. Nada e inventado: o titulo, a fonte, a data e o link vem do RSS do Google Noticias.
"""
import re
import time
import unicodedata
import urllib.parse as _up
import urllib.request as _ur
import xml.etree.ElementTree as _ET
from email.utils import parsedate_to_datetime as _pdt
from concurrent.futures import ThreadPoolExecutor

from precisao import fold, GENERIC_WORDS

LEGAL = {'ltda', 'ltd', 'limited', 'sa', 's', 'a', 'me', 'epp', 'eireli', 'sas', 'srl', 'spa', 'sac', 'cia', 'co', 'inc', 'llc',
         'corp', 'corporation', 'sl', 'slu', 'de', 'do', 'da', 'dos', 'das', 'del', 'la', 'el', 'los', 'las', 'y', 'e', 'and', 'the',
         'comercio', 'industria', 'industrias', 'servicos', 'servicios', 'brasil', 'brazil', 'argentina', 'chile', 'uruguay',
         'paraguay', 'peru', 'mexico', 'colombia', 'ltda.', 'eirelli'}

# Palavras que descrevem o tipo de negocio e nao identificam a empresa (alto risco de homonimo).
DESCRITIVAS = {'logistica', 'logistics', 'logistic', 'transporte', 'transportes', 'transportadora', 'transport', 'alimentos',
               'alimenticia', 'metalurgica', 'metalurgia', 'plasticos', 'plastico', 'embalagens', 'distribuidora', 'distribuicao',
               'atacado', 'atacadista', 'supermercado', 'supermercados', 'farmacia', 'odontologico', 'odontologica', 'dental',
               'medico', 'clinica', 'hospital', 'escola', 'colegio', 'auto', 'pecas', 'agro', 'agricola', 'agropecuaria',
               'construcao', 'construcoes', 'construtora', 'materiais', 'moveis', 'quimica', 'quimicos', 'eletrica', 'eletro',
               'mecanica', 'serralheria', 'madeireira', 'armazem', 'armazens', 'deposito', 'cargas', 'carga', 'express',
               'sul', 'norte', 'leste', 'oeste', 'nacional', 'brasileira', 'central', 'sao', 'santa', 'santo', 'novo', 'nova',
               'bodega', 'almacen', 'almacenes', 'transportes', 'distribuidores', 'importadora', 'exportadora', 'comercial',
               'tecnologia', 'solucoes', 'sistemas', 'engenharia', 'projetos', 'maquinas', 'equipamentos', 'ferramentas',
               'papelaria', 'padaria', 'mercearia', 'mercado', 'loja', 'lojas', 'store', 'shop', 'trading', 'holding', 'participacoes'}

NEG = ['policia', 'preso', 'presos', 'assassin', 'homicid', 'morre', 'morte', 'obituario', 'velorio', 'acidente', 'atropel',
       'roubo', 'furto', 'trafico', 'golpe', 'fraude', 'sorteio', 'horoscopo', 'futebol', 'campeonato', 'torcida', 'casamento',
       'promocao', 'oferta', 'cupom', 'desconto', 'receita de', 'police', 'murder', 'killed', 'obituary', 'arrest', 'coupon',
       'sale ', 'deal of', 'policial', 'muerte', 'asesin', 'detenido', 'accidente', 'robo']

POS = ['expans', 'amplia', 'ampliac', 'inaugur', 'novo centro', 'nova unidade', 'nova fabrica', 'nova planta', 'nova sede',
       'novo galpao', 'galpao', 'centro de distribuicao', 'centro logistico', 'hub logistico', 'armazem', 'armazen', 'deposito',
       'investe', 'investimento', 'aporte', 'obras', 'constru', 'planta', 'fabrica', 'unidade', 'cd ', 'logistic', 'intralogistic',
       'automacao', 'automatiz', 'capacidade', 'contrata', 'vagas', 'aquisicao', 'adquire', 'compra', 'fusao', 'parceria',
       'licenca', 'recuperacao judicial', 'abre', 'abertura', 'lanca', 'cresc', 'faturamento', 'exporta', 'importa',
       'expansion', 'expande', 'amplía', 'inaugura', 'nueva planta', 'nuevo centro', 'nueva sede', 'bodega', 'almacen', 'invierte',
       'inversion', 'construccion', 'ampliacion', 'adquiere', 'adquisicion', 'contrata', 'crecimiento', 'warehouse',
       'distribution center', 'new plant', 'new facility', 'invests', 'investment', 'opens', 'acquires', 'acquisition',
       'expands', 'automation', 'hiring', 'growth', 'supply chain', 'cadena de suministro', 'cadeia de suprimentos']


def tokens(nome):
    toks = [t for t in re.findall(r'[a-z0-9]+', fold(nome)) if t not in LEGAL]
    return toks


def consultavel(nome):
    """So consulta nomes distintivos. Retorna (ok, tokens)."""
    t = tokens(nome)
    util = [x for x in t if x not in GENERIC_WORDS]
    dist = [x for x in util if x not in DESCRITIVAS and len(x) >= 3]
    if not dist:
        return False, t
    if len(dist) == 1 and len(t) == 1 and len(dist[0]) < 5:
        return False, t
    return True, t


def _frase(titulo_fold, toks):
    """A frase do nome (todas as palavras, em ordem, coladas) precisa aparecer no titulo."""
    pat = r'(?<![a-z0-9])' + r'[\s\-\.&,]+'.join(re.escape(x) for x in toks) + r'(?![a-z0-9])'
    return re.search(pat, titulo_fold) is not None


def titulo_casa(titulo, nome, cidade=''):
    ok, toks = consultavel(nome)
    if not ok:
        return False
    tf = fold(titulo)
    if not _frase(tf, toks):
        return False
    util = [x for x in toks if x not in GENERIC_WORDS]
    # nome de uma palavra so: exige a cidade no titulo (reduz homonimo)
    if len(util) == 1 and len(toks) == 1:
        c = fold(cidade).strip()
        if not c or c not in tf:
            return False
    return True


def relevante(titulo):
    tf = fold(titulo) + ' '
    if any(n in tf for n in NEG):
        return False
    return any(p in tf for p in POS)


def escolher(items, nome, cidade='', dias=180, agora=None):
    """items: [{titulo,url,fonte,data(YYYY-MM-DD)}]. Devolve a melhor noticia ou None."""
    agora = agora or time.time()
    lim = time.strftime('%Y-%m-%d', time.gmtime(agora - dias * 86400))
    cand = [i for i in items if i.get('titulo') and i.get('url') and (not i.get('data') or i['data'] >= lim)
            and titulo_casa(i['titulo'], nome, cidade) and relevante(i['titulo'])]
    cand.sort(key=lambda i: i.get('data') or '', reverse=True)
    return cand[0] if cand else None


_LANG = {'pt': {'hl': 'pt-BR', 'gl': 'BR', 'ceid': 'BR:pt-419'}, 'es': {'hl': 'es-419', 'gl': 'MX', 'ceid': 'MX:es-419'},
         'en': {'hl': 'en-US', 'gl': 'US', 'ceid': 'US:en'}}
_CACHE = {}
_TTL = 12 * 3600


def buscar_rss(nome, cidade, lang='pt', dias=180):
    q = '"%s" %s when:%dd' % (nome.replace('"', ''), cidade or '', dias)
    p = dict(_LANG.get(lang, _LANG['pt'])); p['q'] = q.strip()
    url = 'https://news.google.com/rss/search?' + _up.urlencode(p)
    req = _ur.Request(url, headers={'User-Agent': 'Mozilla/5.0 (PAIM Prospect; noticias por empresa)'})
    with _ur.urlopen(req, timeout=12) as r:
        root = _ET.fromstring(r.read())
    items = []
    for it in root.iter('item'):
        titulo = (it.findtext('title') or '').strip()
        s = it.find('source'); fonte = (s.text or '').strip() if s is not None else ''
        if fonte and titulo.endswith(' - ' + fonte):
            titulo = titulo[:-len(' - ' + fonte)]
        try:
            data = _pdt(it.findtext('pubDate') or '').date().isoformat()
        except Exception:
            data = ''
        items.append({'titulo': titulo, 'url': (it.findtext('link') or '').strip(), 'fonte': fonte, 'data': data})
        if len(items) >= 20:
            break
    return items


def noticia_empresa(nome, cidade='', lang='pt', fetch=buscar_rss, dias=180):
    """Retorna (noticia|None, status). status: ok | sem_noticia | nome_generico | erro."""
    ok, _ = consultavel(nome)
    if not ok:
        return None, 'nome_generico'
    key = (fold(nome), fold(cidade), lang)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _TTL:
        return hit[1], 'ok' if hit[1] else 'sem_noticia'
    try:
        items = fetch(nome, cidade, lang, dias)
    except Exception as exc:
        return None, 'erro:' + type(exc).__name__
    n = escolher(items, nome, cidade, dias)
    _CACHE[key] = (time.time(), n)
    return n, 'ok' if n else 'sem_noticia'


def lote(empresas, lang='pt', fetch=buscar_rss, workers=4):
    """empresas: [{id,nome,cidade}] -> {id: {noticia|None, status}}"""
    def um(e):
        n, st = noticia_empresa(e.get('nome', ''), e.get('cidade', ''), lang, fetch)
        return e['id'], {'noticia': n, 'status': st}
    with ThreadPoolExecutor(max_workers=workers) as ex:
        return dict(ex.map(um, empresas))
