"""Construcción de consultas para MongoDB (búsqueda y filtros de /movies).

HU-07: búsqueda por título

"""
import re

def clean_year(value):
    """Convierte a int o devuelve None si viene vacío o inválido."""
    try:
        return int(str(value or "").strip())
    except ValueError:
        return None

def clean_term(q):
    """Devuelve el término sin espacios sobrantes ('' si viene vacío o None)."""
    return (q or "").strip()


def build_query(q=None, genre=None, year_min=None, year_max=None):
    query = {}
    term = clean_term(q)
    if term:
        query["title"] = {"$regex": re.escape(term), "$options": "i"}

    genre = clean_term(genre)
    if genre:
        query["genre"] = genre

    years = {}
    if year_min is not None:
        years["$gte"] = year_min      # incluye el límite inferior
    if year_max is not None:
        years["$lte"] = year_max      # incluye el límite superior
    if years:
        query["year"] = years

    return query