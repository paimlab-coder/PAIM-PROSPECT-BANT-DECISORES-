# -*- coding: utf-8 -*-
"""
PAIM IA PROSPECT - motor de prospeccao para paises fora do Brasil.
VER52-global: alem da America Latina, atende os demais paises do front-end (Americas, Europa, Africa,
Oriente Medio, Asia e Oceania), com termos de busca em varios idiomas.

Fluxo: geocodifica a cidade (Nominatim/OpenStreetMap, com cache em /tmp) ->
le os places do Overture Maps dentro do raio -> classifica pelo segmento
(categorias do Overture + palavras-chave em portugues/espanhol/ingles) ->
calcula o score ICP -> devolve linhas no mesmo formato que o front-end ja usa.

O Brasil continua no paim_engine original; este modulo so e chamado para country_iso != BR.
"""
from __future__ import annotations

import json
import math
import os
import re
import struct
import tempfile
import threading
import time
import unicodedata
import urllib.parse
import urllib.request
import precisao as _prec
from pathlib import Path

SUPPORTED = {
    # America Latina (original)
    'AR': 'Argentina', 'BO': 'Bolivia', 'CL': 'Chile', 'CO': 'Colombia', 'EC': 'Ecuador',
    'MX': 'Mexico', 'PY': 'Paraguay', 'PE': 'Peru', 'UY': 'Uruguay',
    # VER52-global: demais paises do front-end (46 no total, contando o Brasil no paim_engine)
    'VE': 'Venezuela', 'GT': 'Guatemala', 'HN': 'Honduras', 'SV': 'El Salvador', 'NI': 'Nicaragua',
    'CR': 'Costa Rica', 'PA': 'Panama', 'DO': 'Dominican Republic', 'JM': 'Jamaica', 'TT': 'Trinidad and Tobago',
    'US': 'United States', 'CA': 'Canada',
    'PT': 'Portugal', 'ES': 'Spain', 'FR': 'France', 'DE': 'Germany', 'IT': 'Italy', 'GB': 'United Kingdom',
    'NL': 'Netherlands', 'BE': 'Belgium', 'PL': 'Poland',
    'AO': 'Angola', 'MZ': 'Mozambique', 'ZA': 'South Africa', 'MA': 'Morocco', 'EG': 'Egypt',
    'AE': 'United Arab Emirates', 'SA': 'Saudi Arabia', 'TR': 'Turkey',
    'CN': 'China', 'IN': 'India', 'JP': 'Japan', 'KR': 'South Korea', 'ID': 'Indonesia', 'VN': 'Vietnam',
    'AU': 'Australia',
}

# Idioma usado na busca de cidades no Wikidata (fallback da geocodificacao).
COUNTRY_LANG = {'PT': 'pt', 'AO': 'pt', 'MZ': 'pt', 'FR': 'fr', 'MA': 'fr', 'BE': 'fr', 'DE': 'de', 'IT': 'it',
                'NL': 'nl', 'PL': 'pl', 'US': 'en', 'CA': 'en', 'GB': 'en', 'JM': 'en', 'TT': 'en', 'ZA': 'en',
                'EG': 'en', 'AE': 'en', 'SA': 'en', 'TR': 'en', 'CN': 'en', 'IN': 'en', 'JP': 'en', 'KR': 'en',
                'ID': 'en', 'VN': 'en', 'AU': 'en'}  # demais: 'es'


WANTED_COLUMNS = ('id', 'names', 'categories', 'basic_category', 'taxonomy', 'confidence',
                  'websites', 'emails', 'phones', 'addresses', 'geometry', 'bbox')

# Teto de seguranca para o plano gratuito do Render (512 MB).
MAX_SCANNED = int(os.environ.get('LATAM_MAX_SCANNED', '150000'))

# A politica do Nominatim exige um User-Agent que identifique o app e um contato.
NOMINATIM_URL = os.environ.get('NOMINATIM_URL', 'https://nominatim.openstreetmap.org/search')
NOMINATIM_UA = os.environ.get('NOMINATIM_UA', 'PAIM-IA-Prospect/1.0 (paim-prospect-ia.onrender.com)')

RUNTIME = Path(tempfile.gettempdir()) / 'paim_prospect_runtime'
RUNTIME.mkdir(parents=True, exist_ok=True)
GEO_CACHE_FILE = RUNTIME / 'geocode_latam.json'
_geo_lock = threading.Lock()
_last_geo_call = [0.0]


def norm(v) -> str:
    s = unicodedata.normalize('NFD', str(v or ''))
    return ''.join(c for c in s if unicodedata.category(c) != 'Mn').lower().strip()


# ---------------------------------------------------------------- segmentos
# Cada segmento: termos procurados nas categorias do Overture (ingles) e no nome da empresa.
SEGMENTS = {
    'depositos de mercadorias para terceiros, exceto armazens gerais e guarda-moveis': (
        ['warehouse', 'storage', 'logistic', 'distribution'],
        ['deposito', 'almacen', 'bodega', 'logistica', 'storage', 'warehouse']),
    'operador logistico': (
        ['logistic', 'freight', 'cargo', 'shipping', 'warehouse', 'distribution', 'courier'],
        ['logistica', 'logistic', 'cargo', 'operador', 'almacen', 'bodega', 'deposito', '3pl']),
    'centro de distribuicao': (
        ['distribution', 'warehouse', 'wholesale', 'logistic'],
        ['distribucion', 'distribuidora', 'centro de distribucion', 'cedis', 'almacen', 'bodega']),
    'transportadora': (
        ['freight', 'trucking', 'cargo', 'moving', 'courier', 'transport', 'logistic'],
        ['transporte', 'transportes', 'fletes', 'cargas', 'camiones', 'logistica', 'mudanzas']),
    'alimentos': (
        ['food_production', 'food_manufactur', 'food_processing', 'bakery_wholesale', 'meat_wholesale', 'food_distribut'],
        ['alimentos', 'alimenticia', 'frigorifico', 'lacteos', 'molino', 'conservas', 'embutidos', 'panificadora']),
    'bebidas': (
        ['brewery', 'beverage', 'winery', 'distillery', 'bottl', 'soft_drink'],
        ['bebidas', 'cerveceria', 'cerveza', 'embotelladora', 'vinos', 'bodega de vinos', 'destileria']),
    'eletrodomesticos': (
        ['appliance', 'electronics_manufact'],
        ['electrodomesticos', 'linea blanca', 'appliance']),
    'autopecas': (
        ['auto_parts', 'automotive_parts', 'car_parts', 'tire'],
        ['autopartes', 'repuestos', 'refacciones', 'autopecas', 'neumaticos', 'llantas']),
    'metalurgica': (
        ['metal', 'steel', 'foundry', 'welding', 'machining'],
        ['metalurgica', 'metalmecanica', 'fundicion', 'aceros', 'metales', 'estructuras metalicas']),
    'moveleira': (
        ['furniture_manufact', 'furniture_wholesale', 'cabinet', 'woodwork'],
        ['muebles', 'muebleria', 'carpinteria', 'maderas']),
    'farmaceutica': (
        ['pharmaceutical', 'drugstore_wholesale', 'medical_supply', 'laboratory'],
        ['farmaceutica', 'laboratorio', 'laboratorios', 'drogueria', 'pharma']),
    'atacadista': (
        ['wholesale', 'distribut', 'wholesaler'],
        ['mayorista', 'distribuidora', 'importadora', 'comercializadora', 'al por mayor']),
    'supermercado': (
        ['supermarket', 'grocery', 'hypermarket', 'wholesale_store'],
        ['supermercado', 'hipermercado', 'autoservicio', 'mercado']),
    'e-commerce': (
        ['e_commerce', 'ecommerce', 'online_shop', 'internet_shop', 'fulfillment'],
        ['ecommerce', 'e-commerce', 'tienda online', 'fulfillment']),
    'agronegocio': (
        ['agricultur', 'farm', 'agro', 'grain', 'livestock', 'seed'],
        ['agro', 'agricola', 'agropecuaria', 'granos', 'semillas', 'acopio', 'cooperativa']),
    'fertilizantes': (
        ['fertilizer', 'agrochemical'],
        ['fertilizantes', 'agroquimicos', 'abonos']),
    'papel e celulose': (
        ['paper', 'pulp', 'packaging', 'cardboard'],
        ['papel', 'celulosa', 'carton', 'papelera', 'empaques', 'embalajes']),
    'plasticos': (
        ['plastic', 'packaging', 'polymer'],
        ['plasticos', 'plastico', 'polimeros', 'envases', 'empaques']),
    'quimica': (
        ['chemical', 'chemist_wholesale', 'industrial_gas', 'paint_manufact'],
        ['quimica', 'quimicos', 'pinturas', 'solventes', 'resinas']),
    'textil': (
        ['textile', 'clothing_manufact', 'garment', 'fabric'],
        ['textil', 'textiles', 'confecciones', 'hilanderia', 'telas']),
    'construcao': (
        ['construction', 'building_supplies', 'contractor', 'cement', 'hardware_wholesale'],
        ['construccion', 'constructora', 'materiales de construccion', 'cementos', 'ferreteria industrial']),
    'siderurgia': (
        ['steel', 'iron', 'metal_mill', 'foundry'],
        ['siderurgica', 'acerias', 'aceros', 'hierro', 'laminados']),

    'industria geral': (
        ['industrial_company', 'commercial_industrial', 'manufactur', 'factory'],
        ['industria', 'fabrica', 'manufactura', 'industrial']),
    'varejo': (
        ['department_store', 'home_improvement_store', 'building_supply_store', 'discount_store', 'appliance_store'],
        ['tiendas por departamento', 'tienda por departamentos', 'home center', 'almacenes']),
    'vinicola': (
        ['winery', 'wine_wholesaler'],
        ['vinicola', 'vitivinicola', 'bodega de vinos', 'vinos', 'viñedos', 'vinedos']),
    'embalagens': (
        ['packaging_contractors_and_service', 'b2b_rubber_and_plastics', 'plastic_manufacturer'],
        ['envases', 'embalajes', 'empaques', 'packaging', 'cartones', 'corrugado']),
    'automotiva': (
        ['auto_manufacturers_and_distributors', 'motorcycle_manufacturer', 'trucks_and_industrial_vehicles'],
        ['automotriz', 'ensambladora', 'terminal automotriz', 'autopartista', 'camiones']),
    'cadeia fria': (
        ['frozen_foods'],
        ['frigorifico', 'camara frigorifica', 'cadena de frio', 'cold storage', 'frio logistico', 'refrigerados']),
    'saude e hospitalar': (
        ['pharmaceutical_products_wholesaler', 'hospital_equipment_and_supplies', 'b2b_medical_support_services', 'medical_supply'],
        ['insumos medicos', 'insumos hospitalarios', 'distribuidora de medicamentos', 'drogueria mayorista', 'material medico quirurgico']),
    'madeira e derivados': (
        ['saw_mill', 'wood_and_pulp', 'lumber_store', 'woodworking_supply_store'],
        ['maderera', 'aserradero', 'maderas', 'tableros', 'contrachapado']),
    'self storage e guarda-moveis': (
        ['self_storage_facility', 'storage_facility'],
        ['self storage', 'autoalmacenaje', 'mini bodega', 'minibodega', 'trasteros', 'guardamuebles', 'guarda-moveis']),
}


# VER52-global: termos de nome em ingles, alemao, frances, italiano, holandes, polones e portugues (Portugal/Africa).
NAME_TERMS_INTL = {
    'depositos de mercadorias para terceiros, exceto armazens gerais e guarda-moveis': [
        'warehous', 'storage', 'logistics', 'lagerhaus', 'logistik', 'entrepot', 'stockage', 'magazzin', 'magazijn',
        'opslag', 'magazyn', 'armazem', 'armazenagem'],
    'operador logistico': [
        'logistics', 'logistik', 'logistique', 'logistica', 'logistiek', 'logistyka', 'spedition', 'freight',
        'fulfil', 'warehous', '3pl', 'expedition'],
    'centro de distribuicao': [
        'distribution', 'distribuzione', 'distributie', 'dystrybuc', 'verteilzentrum', 'logistikzentrum',
        'warehous', 'centre logistique', 'centro logistico'],
    'transportadora': [
        'transport', 'trucking', 'haulage', 'freight', 'spedition', 'transporte', 'trasporti', 'vervoer',
        'cargo', 'carga'],
    'alimentos': ['food', 'foods', 'lebensmittel', 'alimentaire', 'alimentari', 'voeding', 'zywnosc', 'meat',
                  'dairy', 'molkerei', 'bakery', 'alimentar'],
    'bebidas': ['beverage', 'drinks', 'brewery', 'brauerei', 'getranke', 'brasserie', 'boissons', 'birrificio',
                'bevande', 'brouwerij', 'browar', 'bottling', 'winery', 'distillery'],
    'eletrodomesticos': ['appliance', 'hausgerate', 'electromenager', 'elettrodomestic', 'huishoudelijk'],
    'autopecas': ['auto parts', 'automotive', 'autoteile', 'kfz', 'pieces auto', 'ricambi', 'auto onderdelen',
                  'czesci', 'pecas auto', 'tyre', 'tire'],
    'metalurgica': ['metal', 'steel', 'stahl', 'metallbau', 'metallurgie', 'metallurgica', 'metaal', 'stalow',
                    'foundry', 'giesserei', 'fonderie', 'machining'],
    'moveleira': ['furniture', 'mobel', 'meubles', 'mobili', 'meubel', 'meble', 'mobiliario', 'woodwork'],
    'farmaceutica': ['pharma', 'pharmaceutical', 'pharmazie', 'farmaceutic', 'farmaceutisch', 'farmaceutyk',
                     'laborator', 'medical supply'],
    'atacadista': ['wholesale', 'grosshandel', 'grossiste', 'ingrosso', 'groothandel', 'hurtownia', 'grossista',
                   'distributor', 'cash & carry', 'cash and carry'],
    'supermercado': ['supermarket', 'hypermarket', 'supermarkt', 'supermarche', 'hypermarche', 'ipermercato',
                     'grocery'],
    'e-commerce': ['e-commerce', 'ecommerce', 'online shop', 'versandhandel', 'fulfil', 'webshop'],
    'agronegocio': ['agri', 'agrar', 'agricole', 'agricol', 'landbouw', 'rolnicz', 'grain', 'seed', 'cooperative',
                    'genossenschaft'],
    'fertilizantes': ['fertili', 'dunger', 'engrais', 'concimi', 'kunstmest', 'nawozy', 'adubos', 'agrochem'],
    'papel e celulose': ['paper', 'pulp', 'papier', 'cartiera', 'cartotecnica', 'papel', 'packaging', 'verpackung',
                         'emballage', 'imballaggi', 'cardboard'],
    'plasticos': ['plastic', 'kunststoff', 'plastique', 'plastica', 'kunststof', 'tworzyw', 'polymer', 'packaging'],
    'quimica': ['chemical', 'chemie', 'chimie', 'chimica', 'chemia', 'quimica', 'coatings', 'paints'],
    'textil': ['textile', 'textil', 'tessile', 'textiel', 'tekstyl', 'garment', 'apparel', 'clothing'],
    'construcao': ['construction', 'bauunternehmen', 'hochbau', 'tiefbau', 'baustoff', 'batiment', 'costruzion', 'bouw', 'budow', 'building materials',
                   'construcao'],
    'siderurgia': ['steel', 'stahlwerk', 'acier', 'acciaieria', 'staal', 'stalownia', 'siderurgia', 'iron'],
}

NAME_TERMS_INTL.update({
    'industria geral': ['manufactur', 'factory', 'industrie', 'fabbrica', 'fabriek', 'fabryka', 'fabrica'],
    'varejo': ['department store', 'warenhaus', 'grand magasin', 'grande magazzino', 'warenhuis', 'dom handlowy', 'retail'],
    'vinicola': ['winery', 'weingut', 'domaine', 'cantina', 'wijnhuis', 'winnica', 'vinicola', 'adega'],
    'embalagens': ['packaging', 'verpackung', 'emballage', 'imballaggi', 'verpakking', 'opakowania', 'embalagens'],
    'automotiva': ['automotive', 'automobil', 'automobile', 'automotivo', 'car manufactur'],
    'cadeia fria': ['cold storage', 'cold chain', 'kuhlhaus', 'kuhllager', 'entrepot frigorifique', 'magazzino frigorifero', 'koelhuis', 'chlodnia', 'frigorifico'],
    'saude e hospitalar': ['medical supply', 'medizinbedarf', 'materiel medical', 'forniture mediche', 'medische hulpmiddelen', 'hospitalar'],
    'madeira e derivados': ['sawmill', 'lumber', 'timber', 'sagewerk', 'scierie', 'segheria', 'zagen', 'tartak', 'madeireira', 'serraria'],
    'self storage e guarda-moveis': ['self storage', 'self-storage', 'selfstorage', 'guarda-moveis', 'storage unit', 'lagerbox', 'garde-meuble'],
})


def segment_terms(segment: str, segment_es: str = '', segment_en: str = ''):
    cats, names = SEGMENTS.get(norm(segment), ([], []))
    names = names + NAME_TERMS_INTL.get(norm(segment), [])
    # Palavras genericas ("centro", "center", "servicios"...) nao viram termo: casavam com escolas e clinicas.
    extra = _prec.useful_words(segment_es, segment_en)
    if not cats and not names:
        # Segmento desconhecido: usa as palavras do proprio nome do segmento.
        words = _prec.useful_words(segment)
        return words, words + extra
    return cats, names + extra


# ---------------------------------------------------------------- geocodificacao
def _load_geo_cache() -> dict:
    try:
        return json.loads(GEO_CACHE_FILE.read_text(encoding='utf-8'))
    except Exception:
        return {}


def _get_json(url, headers=None, timeout=20):
    req = urllib.request.Request(url, headers={'User-Agent': NOMINATIM_UA, 'Accept-Language': 'es,pt,en', **(headers or {})})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode('utf-8'))


COUNTRY_QID = {'AR': 'Q414', 'BO': 'Q750', 'CL': 'Q298', 'CO': 'Q739', 'EC': 'Q736',
               'MX': 'Q96', 'PY': 'Q733', 'PE': 'Q419', 'UY': 'Q77',
               'VE': 'Q717', 'GT': 'Q774', 'HN': 'Q783', 'SV': 'Q792', 'NI': 'Q811', 'CR': 'Q800', 'PA': 'Q804',
               'DO': 'Q786', 'JM': 'Q766', 'TT': 'Q754', 'US': 'Q30', 'CA': 'Q16', 'PT': 'Q45', 'ES': 'Q29',
               'FR': 'Q142', 'DE': 'Q183', 'IT': 'Q38', 'GB': 'Q145', 'NL': 'Q55', 'BE': 'Q31', 'PL': 'Q36',
               'AO': 'Q916', 'MZ': 'Q1029', 'ZA': 'Q258', 'MA': 'Q1028', 'EG': 'Q79', 'AE': 'Q878', 'SA': 'Q851',
               'TR': 'Q43', 'CN': 'Q148', 'IN': 'Q668', 'JP': 'Q17', 'KR': 'Q884', 'ID': 'Q252', 'VN': 'Q881',
               'AU': 'Q408'}
CITY_TYPES = {'city', 'town', 'village', 'municipality', 'locality', 'district', 'county'}


def _photon(city, region, iso):
    """Photon (komoot, dados OpenStreetMap): gratuito, sem chave, considera a provincia/estado."""
    q = urllib.parse.urlencode({'q': f'{city}, {region}, {SUPPORTED.get(iso, iso)}', 'limit': 10})
    data = _get_json('https://photon.komoot.io/api/?' + q)
    best = None
    for f in data.get('features') or []:
        pr = f.get('properties') or {}
        if (pr.get('countrycode') or '').upper() != iso:
            continue
        coords = (f.get('geometry') or {}).get('coordinates') or []
        if len(coords) < 2:
            continue
        rank = 0
        if norm(pr.get('name')) == norm(city):
            rank += 2
        st = norm(pr.get('state'))
        if region and st and (norm(region) in st or st in norm(region)):
            rank += 2
        if (pr.get('type') or pr.get('osm_value') or '') in CITY_TYPES or pr.get('osm_value') in CITY_TYPES:
            rank += 1
        if best is None or rank > best[0]:
            best = (rank, float(coords[1]), float(coords[0]), ', '.join(x for x in [pr.get('name'), pr.get('state'), pr.get('country')] if x))
    return best[1:] if best else None


def _wikidata(city, iso):
    """Wikidata (CC0): cidade com o pais certo (P17) e coordenadas (P625)."""
    W = 'https://www.wikidata.org/w/api.php?'
    lang = COUNTRY_LANG.get(iso, 'es')
    s = _get_json(W + urllib.parse.urlencode({'action': 'wbsearchentities', 'search': city, 'language': lang,
                                               'type': 'item', 'limit': 8, 'format': 'json'}))
    ids = [x['id'] for x in s.get('search') or []]
    if not ids:
        return None
    e = _get_json(W + urllib.parse.urlencode({'action': 'wbgetentities', 'ids': '|'.join(ids), 'props': 'claims|labels',
                                               'languages': lang, 'format': 'json'}))
    for i in ids:
        c = ((e.get('entities') or {}).get(i) or {}).get('claims') or {}
        pais = [x.get('mainsnak', {}).get('datavalue', {}).get('value', {}).get('id') for x in c.get('P17', [])]
        coord = [x.get('mainsnak', {}).get('datavalue', {}).get('value') for x in c.get('P625', [])]
        coord = [v for v in coord if isinstance(v, dict) and 'latitude' in v]
        if COUNTRY_QID.get(iso) in pais and coord:
            return float(coord[0]['latitude']), float(coord[0]['longitude']), f'{city} (Wikidata {i})'
    return None


def _nominatim(city, region, iso):
    with _geo_lock:  # no maximo 1 requisicao por segundo (politica do Nominatim)
        wait = 1.1 - (time.time() - _last_geo_call[0])
        if wait > 0:
            time.sleep(wait)
        try:
            params = {'city': city, 'state': region, 'countrycodes': iso.lower(), 'format': 'jsonv2', 'limit': 1}
            data = _get_json(NOMINATIM_URL + '?' + urllib.parse.urlencode(params))
        finally:
            _last_geo_call[0] = time.time()
    if data:
        return float(data[0]['lat']), float(data[0]['lon']), data[0].get('display_name', '')
    return None


def remember_geo(city: str, region: str, iso: str, lat: float, lon: float):
    """Guarda no cache do servidor as coordenadas obtidas pelo navegador (proximas buscas nao precisam localizar de novo)."""
    key = f'{iso}|{norm(region)}|{norm(city)}'
    cache = _load_geo_cache()
    cache[key] = [lat, lon, 'navegador']
    try:
        GEO_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding='utf-8')
    except Exception:
        pass


def geocode(city: str, region: str, iso: str):
    key = f'{iso}|{norm(region)}|{norm(city)}'
    cache = _load_geo_cache()
    if key in cache:
        return tuple(cache[key])
    errors = []
    # Ordem: Photon (considera a provincia) -> Wikidata -> Nominatim. Se um servico limitar (HTTP 429), tenta o proximo.
    for name, fn in (('Photon', lambda: _photon(city, region, iso)),
                     ('Wikidata', lambda: _wikidata(city, iso)),
                     ('Nominatim', lambda: _nominatim(city, region, iso))):
        try:
            hit = fn()
        except Exception as exc:
            errors.append(f'{name}: {type(exc).__name__}: {exc}')
            continue
        if hit:
            cache[key] = list(hit)
            try:
                GEO_CACHE_FILE.write_text(json.dumps(cache, ensure_ascii=False), encoding='utf-8')
            except Exception:
                pass
            return hit
        errors.append(f'{name}: sem resultado')
    raise LookupError(f'Não foi possível localizar {city} / {region} ({iso}). Detalhes: ' + ' | '.join(errors))


# ---------------------------------------------------------------- acesso ao Overture (catalogo STAC) com repeticao
def _stem(s: str) -> str:
    """Singulariza cada token (warehouses -> warehouse, companies -> company): a taxonomia nova do Overture
    trocou muitos nomes de plural para singular, entao casamos pelas duas formas."""
    out = []
    for tok in re.split(r'([_\s]+)', str(s or '')):
        if tok.endswith('ies') and len(tok) > 4:
            tok = tok[:-3] + 'y'
        elif tok.endswith('s') and not tok.endswith('ss') and len(tok) > 3:
            tok = tok[:-1]
        out.append(tok)
    return ''.join(out)


def _urlopen_retry(url, *args, **kwargs):
    """urlopen com User-Agent identificado e repeticao em HTTP 429/5xx. O catalogo STAC do Overture
    recusava (HTTP 429) o IP compartilhado do Render na primeira tentativa."""
    import urllib.error
    req = url if isinstance(url, urllib.request.Request) else urllib.request.Request(url)
    if not req.has_header('User-agent'):
        req.add_header('User-Agent', NOMINATIM_UA)
    delay = 1.5
    for attempt in range(5):
        try:
            return urllib.request.urlopen(req, *args, **kwargs)
        except urllib.error.HTTPError as exc:
            if exc.code in (429, 500, 502, 503, 504) and attempt < 4:
                time.sleep(delay)
                delay *= 2
                continue
            raise
        except urllib.error.URLError:
            if attempt < 4:
                time.sleep(delay)
                delay *= 2
                continue
            raise


OVERTURE_DEFAULT_RELEASE = '2026-11-18.0'  # ultima conhecida; o Overture mantem so ~2 meses de releases publicas
_release_cache = {'v': None, 't': 0.0}


def overture_release(core=None):
    """Release do Overture sem passar pelo catalogo STAC: 1) env OVERTURE_RELEASE; 2) listagem anonima do
    bucket S3 (host diferente do STAC); 3) release padrao conhecida."""
    env = os.environ.get('OVERTURE_RELEASE')
    if env:
        return env
    if _release_cache['v'] and time.time() - _release_cache['t'] < 6 * 3600:
        return _release_cache['v']
    found = None
    try:
        import urllib.request, xml.etree.ElementTree as ET
        url = 'https://overturemaps-us-west-2.s3.amazonaws.com/?list-type=2&prefix=release/&delimiter=/'
        req = urllib.request.Request(url, headers={'User-Agent': NOMINATIM_UA})
        with urllib.request.urlopen(req, timeout=15) as r:
            root = ET.fromstring(r.read())
        ns = {'s': root.tag.split('}')[0].strip('{')}
        names = [e.text.split('/')[1] for e in root.findall('.//s:CommonPrefixes/s:Prefix', ns)
                 if e.text and re.match(r'release/\d{4}-\d{2}-\d{2}\.\d+/', e.text)]
        if names:
            found = sorted(names)[-1]
    except Exception:
        found = None
    _release_cache['v'] = found or OVERTURE_DEFAULT_RELEASE
    _release_cache['t'] = time.time()
    return _release_cache['v']


READ_COLUMNS = ('id', 'names', 'categories', 'basic_category', 'taxonomy', 'confidence',
                'websites', 'emails', 'phones', 'addresses', 'bbox')  # sem geometry/sources: bem menos memoria


def s3_reader(release, bbox, source=None, filesystem=None):
    """Leitor por arquivo (FileByFileReader) do Parquet de places do Overture."""
    import pyarrow.fs as pafs
    if source is None:
        source = f'overturemaps-us-west-2/release/{release}/theme=places/type=place'
    if filesystem is None:
        filesystem = pafs.S3FileSystem(anonymous=True, region='us-west-2', connect_timeout=20, request_timeout=60)
    return FileByFileReader(source, bbox, filesystem)


MAX_RSS_MB = int(os.environ.get('LATAM_MAX_RSS_MB', '400'))


def _rss_mb():
    try:
        with open('/proc/self/status') as f:
            for line in f:
                if line.startswith('VmRSS:'):
                    return int(line.split()[1]) // 1024
    except Exception:
        pass
    return 0


class FileByFileReader:
    """Le o Parquet do Overture UM ARQUIVO POR VEZ, so os grupos de linhas que cruzam o bbox, e para antes de
    estourar a memoria do Render gratuito (devolve o que ja achou; .truncated=True e .stop_reason explicam)."""

    def __init__(self, source, bbox, filesystem, max_rss_mb=None, files=None):
        self.source, self.bbox, self.fs = source, bbox, filesystem
        self.files = files
        self.max_rss = MAX_RSS_MB if max_rss_mb is None else max_rss_mb
        self.truncated = False
        self.stop_reason = ''
        self.files_total = 0
        self.files_done = 0

    def _files(self):
        if self.files is not None:
            return list(self.files)
        import pyarrow.fs as pafs
        infos = self.fs.get_file_info(pafs.FileSelector(self.source, recursive=False))
        return sorted(i.path for i in infos if i.type == pafs.FileType.File)

    def __iter__(self):
        import gc
        import pyarrow.parquet as pq
        xmin, ymin, xmax, ymax = self.bbox
        files = self._files()
        self.files_total = len(files)
        for path in files:
            if self.max_rss and _rss_mb() > self.max_rss:
                self.truncated = True
                self.stop_reason = f'memoria perto do limite ({_rss_mb()} MB) apos {self.files_done}/{self.files_total} arquivos'
                return
            f = self.fs.open_input_file(path)
            try:
                pf = pq.ParquetFile(f)
                md = pf.metadata
                names = [md.schema.column(i).path for i in range(md.num_columns)]
                ix = {n: names.index(n) for n in ('bbox.xmin', 'bbox.xmax', 'bbox.ymin', 'bbox.ymax') if n in names}
                cols = [c for c in READ_COLUMNS if c in pf.schema_arrow.names]
                keep = []
                for rg in range(md.num_row_groups):
                    g = md.row_group(rg)
                    ok = True
                    if len(ix) == 4:
                        try:
                            s = {k: g.column(i).statistics for k, i in ix.items()}
                            if (s['bbox.xmin'].min >= xmax or s['bbox.xmax'].max <= xmin
                                    or s['bbox.ymin'].min >= ymax or s['bbox.ymax'].max <= ymin):
                                ok = False
                        except Exception:
                            ok = True  # sem estatistica: le o grupo para nao perder dados
                    if ok:
                        keep.append(rg)
                if keep:
                    for batch in pf.iter_batches(batch_size=2048, row_groups=keep, columns=cols):
                        yield batch
                        if self.max_rss and _rss_mb() > self.max_rss:
                            self.truncated = True
                            self.stop_reason = f'memoria perto do limite ({_rss_mb()} MB) no arquivo {self.files_done + 1}/{self.files_total}'
                            return
            finally:
                try:
                    f.close()
                except Exception:
                    pass
                pf = md = None
                gc.collect()
            self.files_done += 1


def stac_files(release, bbox):
    """Lista de arquivos do Overture que cruzam o bbox, via STAC (uma unica requisicao a collections.parquet,
    com repeticao em 429). E o caminho que funcionava antes. Levanta excecao com o motivo real se falhar."""
    import io
    import pyarrow.parquet as pq
    import pyarrow.compute as pc
    xmin, ymin, xmax, ymax = bbox
    url = f'https://stac.overturemaps.org/{release}/collections.parquet'
    with _urlopen_retry(url, timeout=60) as resp:
        data = resp.read()
    try:
        table = pq.read_table(io.BytesIO(data), columns=['collection', 'type', 'bbox', 'assets'])
    except Exception:
        table = pq.read_table(io.BytesIO(data))
    del data
    flt = ((pc.field('collection') == 'place') & (pc.field('type') == 'Feature')
           & (pc.field('bbox', 'xmin') < xmax) & (pc.field('bbox', 'xmax') > xmin)
           & (pc.field('bbox', 'ymin') < ymax) & (pc.field('bbox', 'ymax') > ymin))
    hit = table.filter(flt)
    out = []
    for a in hit.column('assets').to_pylist():
        href = a['aws']['alternate']['s3']['href']
        out.append(href[len('s3://'):] if href.startswith('s3://') else href)
    return out


def _patch_overture_http(core):
    if getattr(core, '_paim_http_patched', False):
        return
    core.urlopen = _urlopen_retry
    core._paim_http_patched = True


# ---------------------------------------------------------------- utilidades
def haversine_km(lat1, lon1, lat2, lon2):
    r = 6371.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def bbox_around(lat, lon, km):
    dlat = km / 111.32
    dlon = km / (111.32 * max(0.2, math.cos(math.radians(lat))))
    return (lon - dlon, lat - dlat, lon + dlon, lat + dlat)


def point_of(rec):
    """Coordenadas do place: usa a geometria WKB (ponto) ou o centro do bbox."""
    g = rec.get('geometry')
    if isinstance(g, (bytes, bytearray)) and len(g) >= 21:
        try:
            order = '<' if g[0] == 1 else '>'
            gtype = struct.unpack(order + 'I', g[1:5])[0]
            if gtype % 1000 == 1:
                x, y = struct.unpack(order + 'dd', g[5:21])
                return y, x
        except Exception:
            pass
    b = rec.get('bbox') or {}
    try:
        return (b['ymin'] + b['ymax']) / 2, (b['xmin'] + b['xmax']) / 2
    except Exception:
        return None


def first(lst):
    if isinstance(lst, (list, tuple)) and lst:
        return lst[0]
    return None


def text_of_categories(rec):
    parts = []
    cat = rec.get('categories') or {}
    if isinstance(cat, dict):
        parts.append(cat.get('primary') or '')
        parts.extend(cat.get('alternate') or [])
    for k in ('basic_category',):
        if rec.get(k):
            parts.append(str(rec[k]))
    tax = rec.get('taxonomy')
    if isinstance(tax, dict):
        parts.append(str(tax.get('primary') or ''))
        parts.extend(str(x) for x in (tax.get('hierarchy') or []))
    return ' '.join(norm(p) for p in parts if p)


def name_of(rec):
    n = rec.get('names') or {}
    return (n.get('primary') if isinstance(n, dict) else None) or ''


# ---------------------------------------------------------------- prospeccao
def prospect(iso, region, city, segment, segment_es='', km=60, limit=50, min_score=0, segment_en='', reader_factory=None, lat=None, lon=None, precisao='alta'):
    iso = (iso or '').upper()
    if iso not in SUPPORTED:
        raise ValueError(f'País não suportado: {iso}. Disponíveis: {", ".join(sorted(SUPPORTED))}.')
    if lat is not None and lon is not None:
        # Coordenadas localizadas pelo navegador do usuario (quando os servicos gratuitos limitam o IP do servidor).
        lat, lon = float(lat), float(lon)
        if not (-90 <= lat <= 90 and -180 <= lon <= 180):
            raise ValueError('Coordenadas invalidas.')
        display = 'coordenadas informadas pelo navegador'
        remember_geo(city, region, iso, lat, lon)
    else:
        lat, lon, display = geocode(city, region, iso)
    bbox = bbox_around(lat, lon, km)

    if reader_factory is None:
        if os.environ.get('OVERTURE_OFF', '0') == '1':
            raise RuntimeError('Overture Maps desligado neste servidor (OVERTURE_OFF=1); usando OpenStreetMap.')
        from overturemaps import core
        _patch_overture_http(core)

        def reader_factory(b):
            import pyarrow.fs as pafs
            release = overture_release(core)
            try:
                files = stac_files(release, b)
            except Exception as exc:
                files = None
                stac_err = f'{type(exc).__name__}: {exc}'
            fs_ = pafs.S3FileSystem(anonymous=True, region='us-west-2', connect_timeout=20, request_timeout=60)
            if files is not None:
                # so os arquivos da regiao, lidos um por vez e com trava de memoria
                return FileByFileReader(None, b, fs_, files=files)
            if os.environ.get('OVERTURE_FULLSCAN', '0') == '1':
                return s3_reader(release, b, filesystem=fs_)
            raise RuntimeError('Catalogo STAC do Overture indisponivel agora (release ' + str(release) + '): ' + stac_err)

    reader = reader_factory(bbox)
    cat_terms, name_terms = segment_terms(segment, segment_es, segment_en)
    scanned = matched = rejected = 0
    truncated = False
    rows = []

    for batch in reader:
        if MAX_RSS_MB and _rss_mb() > MAX_RSS_MB:
            truncated = True  # protege o plano gratuito (512 MB): devolve o que ja foi lido em vez de cair
            break
        # So as colunas usadas: reduz bastante a memoria no plano gratuito (512 MB).
        cols = [c for c in WANTED_COLUMNS if c in batch.schema.names]
        if cols:
            batch = batch.select(cols)
        for rec in batch.to_pylist():
            if scanned >= MAX_SCANNED:
                truncated = True
                break
            scanned += 1
            pt = point_of(rec)
            if not pt:
                rejected += 1
                continue
            dist = haversine_km(lat, lon, pt[0], pt[1])
            if dist > km:
                rejected += 1
                continue
            addr = first(rec.get('addresses')) or {}
            country = (addr.get('country') or '').upper() if isinstance(addr, dict) else ''
            if country and country != iso:
                rejected += 1
                continue
            empresa = name_of(rec)
            cats = text_of_categories(rec)
            cats_s = _stem(cats)
            nm = norm(empresa)
            hit_cat = any(_stem(t) in cats_s for t in cat_terms)
            hit_name = any(t in nm for t in name_terms)
            if not empresa or not (hit_cat or hit_name):
                rejected += 1
                continue
            if _prec.denied(empresa, cats, segment, precisao):
                rejected += 1
                continue
            matched += 1
            phone = first(rec.get('phones')) or ''
            email = first(rec.get('emails')) or ''
            site = first(rec.get('websites')) or ''
            score = (30 if phone else 0) + (25 if email else 0) + (20 if site else 0) + 25
            if score < min_score:
                continue
            cat = rec.get('categories') or {}
            rows.append({
                'id': rec.get('id') or f'{iso}-{scanned}',
                'empresa': empresa,
                'categoria': (cat.get('primary') if isinstance(cat, dict) else '') or '',
                'segmento': segment,
                'endereco': (addr.get('freeform') if isinstance(addr, dict) else '') or '',
                'cidade': (addr.get('locality') if isinstance(addr, dict) else '') or city,
                'uf': (addr.get('region') if isinstance(addr, dict) else '') or region,
                'cep': (addr.get('postcode') if isinstance(addr, dict) else '') or '',
                'pais': SUPPORTED[iso],
                'telefone': phone,
                'email': email,
                'website': site,
                'latitude': round(pt[0], 6),
                'longitude': round(pt[1], 6),
                'distancia_km': round(dist, 1),
                'score': score,
                'confianca': rec.get('confidence'),
                'origem': 'Overture Maps',
            })
        if truncated:
            break

    rows.sort(key=lambda r: (-r['score'], r['distancia_km']))
    if getattr(reader, 'truncated', False):
        truncated = True
    aviso = ''
    if truncated:
        aviso = ('Resultado PARCIAL: a leitura parou para nao derrubar o servidor gratuito'
                 + (' (' + reader.stop_reason + ')' if getattr(reader, 'stop_reason', '') else '')
                 + '. Use raio menor ou tente de novo.')
    return {
        'ok': True,
        'aviso': aviso,
        'country_iso': iso,
        'country': SUPPORTED[iso],
        'center': {'lat': lat, 'lon': lon, 'label': display},
        'rows': rows[:limit],
        'scanned': scanned,
        'matched': matched,
        'rejected': rejected,
        'truncated': truncated,
        'source': 'Overture Maps',
    }
