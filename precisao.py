# -*- coding: utf-8 -*-
"""Filtro de precisao dos segmentos B2B (usado pelo motor do Brasil e pelo motor internacional).

Problema corrigido: em "Centro de distribuicao", a palavra generica "centro" (do nome do segmento em
espanhol) casava com "Residencia Estudiantil Del Centro" e "Centro Odontologico". Agora:
  1) palavras genericas nao viram termo de busca por nome;
  2) escolas, clinicas, igrejas, hoteis etc. sao rejeitados nos segmentos industriais/logisticos
     (modo 'alta', o padrao; o modo 'ampla' desliga o filtro).
"""
import re
import unicodedata


def fold(x) -> str:
    return ''.join(c for c in unicodedata.normalize('NFD', str(x or '')) if unicodedata.category(c) != 'Mn').lower()


# Palavras genericas: nunca servem sozinhas como termo de busca por nome.
GENERIC_WORDS = {
    'centro', 'center', 'centre', 'centrum', 'empresa', 'empresas', 'company', 'companies', 'servicio', 'servicios',
    'service', 'services', 'servico', 'servicos', 'industria', 'industrias', 'industry', 'industrial', 'comercio',
    'trade', 'mercado', 'market', 'sector', 'setor', 'general', 'geral', 'productos', 'products', 'produtos',
    'para', 'terceros', 'third', 'party', 'exceto', 'excepto', 'except', 'comercial', 'commercial', 'grupo', 'group',
}

# Instituicoes que nao sao alvo B2B de armazenagem/intralogistica (nome ou categoria).
DENY_NAME = [
    'escuela', 'escola', 'colegio', 'liceo', 'school', 'kinder', 'jardin de infantes', 'creche', 'guarderia',
    'universidad', 'universidade', 'university', 'facultad', 'faculdade', 'instituto de ensino', 'academia de',
    'odontol', 'dental', 'dentista', 'dentist', 'clinica', 'clinic', 'consultorio', 'policlinica', 'sanatorio',
    'residencia', 'residencial', 'estudiantil', 'student', 'hogar de', 'hospedaje', 'hostel', 'hotel', 'pousada', 'posada',
    'iglesia', 'igreja', 'church', 'parroquia', 'capilla', 'templo', 'sinagoga', 'mezquita',
    'restaurante', 'restaurant', 'parrilla', 'pizzeria', 'cafeteria', 'cafe ', 'bar ', 'lanchonete', 'heladeria', 'panaderia',
    'gimnasio', 'academia ', 'gym', 'peluqueria', 'barberia', 'salon de belleza', 'estetica', 'spa ',
    'veterinaria', 'peluquer', 'psicolog', 'kinesiolog', 'fisioterap', 'oftalm', 'laboratorio de analisis',
    'juzgado', 'municipalidad', 'intendencia', 'comisaria', 'bomberos', 'biblioteca', 'museo', 'teatro', 'cine ',
    'funeraria', 'cementerio', 'canchas', 'club deportivo', 'club social', 'estadio',
]
DENY_CAT = [
    'school', 'education', 'college', 'university', 'kindergarten', 'dentist', 'dental', 'doctor', 'clinic', 'hospital',
    'place_of_worship', 'religious', 'church', 'hotel', 'lodging', 'hostel', 'student_housing', 'dormitor',
    'restaurant', 'cafe', 'bar_', 'fast_food', 'gym', 'fitness', 'beauty', 'salon', 'barber', 'spa_', 'veterinar',
    'government', 'police', 'fire_station', 'library', 'museum', 'theater', 'cinema', 'funeral', 'cemetery', 'sport',
]

# Segmentos em que clinicas, hoteis, escolas etc. podem ser legitimos (ou o termo ja esta no proprio segmento).
PERMISSIVE = {
    'saude e hospitalar', 'farmaceutica', 'supermercado', 'varejo', 'atacadista', 'bebidas', 'alimentos',
}


def _name_hit(term: str, base: str) -> bool:
    """Casa no INICIO de palavra (odontol -> odontologico) e evita falso positivo no meio
    (dental nao casa com occidental). Termos curtos (<=4 letras) exigem palavra inteira."""
    t = fold(term).strip()
    if not t:
        return False
    tail = r'(?![a-z])' if (len(t) <= 4 and t.isalpha()) else ''
    return re.search(r'(?<![a-z0-9])' + re.escape(t) + tail, base) is not None


def denied(name: str, cats: str, segment: str = '', precisao: str = 'alta') -> bool:
    """True se o registro deve ser rejeitado por ser claramente de outro tipo (escola, clinica, igreja...)."""
    if str(precisao or 'alta').lower() == 'ampla':
        return False
    seg = fold(segment).strip()
    if seg in PERMISSIVE:
        return False
    n = ' ' + fold(name) + ' '
    c = fold(cats)
    if any(_name_hit(t, n) for t in DENY_NAME):
        return True
    return any(t in c for t in DENY_CAT)


def useful_words(*phrases):
    """Palavras do nome do segmento que podem virar termo de busca: >5 letras e nao genericas."""
    out = []
    for ph in phrases:
        for w in re.split(r'[\s,;/()\-]+', fold(ph)):
            if len(w) > 5 and w not in GENERIC_WORDS and w not in out:
                out.append(w)
    return out
