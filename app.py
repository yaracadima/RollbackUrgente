from datetime import datetime, timedelta, timezone
from pathlib import Path
import re
from uuid import uuid4

from flask import Flask, render_template, request, redirect, url_for, abort
from bson.objectid import ObjectId
from bson.errors import InvalidId
from PIL import Image, ImageOps
from pymongo.errors import PyMongoError
from werkzeug.utils import secure_filename

import database as dbase
from filters import build_query, clean_term, clean_year
from movie import Movie
app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 5 * 1024 * 1024

db = dbase.dbConnection()
movies_collection = db["movies"]
bolivia_timezone = timezone(timedelta(hours=-4))

# Validar ID de MongoDB
def get_movie(id):
    try:
        movie = movies_collection.find_one({
            "_id": ObjectId(id)
        })
        if movie is None:
            abort(404, description="Película no encontrada.")
        return movie
    except InvalidId:
        abort(404, description="Película no encontrada.")


def get_showtimes(movie):
    """Return showtimes in a shape that also supports older datetime entries."""
    showtimes = []
    for index, item in enumerate(movie.get("showtimes", []) or []):
        if isinstance(item, dict):
            starts_at = item.get("starts_at")
            showtime = dict(item)
            showtime_id = showtime.get("id") or f"legacy-{index}"
            room = str(showtime.get("room") or "").strip()
        else:
            starts_at = item
            showtime_id = f"legacy-{index}"
            room = ""

        if not isinstance(starts_at, datetime):
            continue
        if starts_at.tzinfo is None:
            starts_at = starts_at.replace(tzinfo=timezone.utc)

        normalized = dict(item) if isinstance(item, dict) else {}
        normalized.update({"id": showtime_id, "starts_at": starts_at, "room": room})
        showtimes.append(normalized)
    return showtimes


def save_showtimes(movie, apply_change):
    # Volver a aplicar la operación sobre los datos actuales si otra escritura se adelanta.
    for _ in range(8):
        previous = movie["showtimes"] if "showtimes" in movie else {"$exists": False}
        year = movie["year"] if "year" in movie else {"$exists": False}
        showtimes = apply_change(movie, get_showtimes(movie))
        result = movies_collection.update_one(
            {"_id": movie["_id"], "showtimes": previous, "year": year},
            {"$set": {"showtimes": showtimes}},
        )
        if result.matched_count:
            return
        movie = get_movie(movie["_id"])

    abort(409, description="Hay varias actualizaciones en curso. Intenta guardar de nuevo.")


def parse_showtime(value):
    """Parse a local Bolivia datetime input and store it as UTC."""
    try:
        local_start = datetime.strptime(value.strip(), "%Y-%m-%dT%H:%M")
    except (AttributeError, ValueError):
        abort(400, description="Selecciona una fecha y hora válidas.")
    return local_start.replace(tzinfo=bolivia_timezone).astimezone(timezone.utc)


def validate_showtime_year(starts_at, movie):
    try:
        movie_year = int(movie.get("year", 1))
    except (TypeError, ValueError):
        movie_year = 1
    if starts_at.astimezone(bolivia_timezone).year < movie_year:
        abort(400, description="La función debe programarse en el año de estreno o después.")


def validate_future_showtime(starts_at):
    if starts_at <= datetime.now(timezone.utc):
        abort(400, description="La fecha y hora de la función deben ser futuras.")

@app.route("/")
def catalog_home():
    return render_template("home.html")

def save_poster(poster, title):
    try:
        with Image.open(poster.stream) as image:
            if image.format not in {"JPEG", "PNG", "WEBP"}:
                abort(400, description="El póster debe ser JPG, PNG o WebP.")
            if image.width * image.height > 20_000_000:
                abort(400, description="La resolución del póster es demasiado grande.")
            image.thumbnail((1800, 1800))
            poster_image = ImageOps.exif_transpose(image).convert("RGB")
    except (OSError, Image.DecompressionBombError):
        abort(400, description="Selecciona un archivo de imagen válido para el póster.")

    title_slug = secure_filename(title).lower().replace("_", "-")[:70] or "pelicula"
    filename = f"{title_slug}-{uuid4().hex}.jpg"
    poster_dir = Path(app.static_folder) / "posters"
    poster_dir.mkdir(parents=True, exist_ok=True)
    poster_image.save(poster_dir / filename, format="JPEG")
    return url_for("static", filename=f"posters/{filename}")


def remove_uploaded_poster(poster_url):
    if not isinstance(poster_url, str):
        return

    prefix = url_for("static", filename="posters/")
    if not poster_url.startswith(prefix):
        return

    filename = poster_url[len(prefix):]
    if not re.fullmatch(r"[a-z0-9_-]+-[a-f0-9]{32}\.jpg", filename):
        return

    try:
        static_dir = Path(app.static_folder).resolve()
        poster_dir = static_dir / "posters"
        if poster_dir.resolve() != poster_dir:
            return
        poster_path = poster_dir / filename
        if poster_path.resolve() != poster_path:
            return
        if movies_collection.find_one({"poster_url": poster_url}, {"_id": 1}):
            return
        poster_path.unlink(missing_ok=True)
    except (OSError, RuntimeError, PyMongoError):
        app.logger.warning("No se pudo limpiar el póster %s.", filename, exc_info=True)


# HU-01: Registrar película
@app.route("/movies/new", methods=["GET", "POST"])
def new_movie():
    if request.method == "GET":
        return render_template("movies/create.html")

    title = request.form.get("title", "").strip()
    genre = request.form.get("genre", "").strip()
    poster_url = request.form.get("poster_url", "").strip()
    synopsis = request.form.get("synopsis", "").strip()
    director = request.form.get("director", "").strip()
    duration_text = request.form.get("duration", "").strip()

    if not title or not genre:
        abort(400, description="El título y el género son obligatorios.")

    try:
        year = int(request.form.get("year", ""))
    except ValueError:
        abort(400, description="El año debe ser un número entero.")
    try:
        duration = int(duration_text) if duration_text else None
        if duration is not None and duration < 1:
            raise ValueError
    except ValueError:
        abort(400, description="La duración debe ser un número entero mayor que cero.")

    showtimes = []
    bolivia = timezone(timedelta(hours=-4))
    for starts_at_text in request.form.getlist("starts_at"):
        starts_at_text = starts_at_text.strip()
        if not starts_at_text:
            continue
        try:
            local_start = datetime.strptime(starts_at_text, "%Y-%m-%dT%H:%M")
        except ValueError:
            abort(400, description="Selecciona una fecha y hora válidas.")

        if local_start.year < year:
            abort(400, description=f"La función debe programarse en {year} o después.")

        showtimes.append(
            local_start.replace(tzinfo=bolivia).astimezone(timezone.utc)
        )

    poster = request.files.get("poster")
    if poster:
        poster_url = save_poster(poster, title)

    movie = Movie(
        title=title,
        genre=genre,
        year=year,
        poster_url=poster_url,
        synopsis=synopsis,
        director=director,
        duration=duration,
        showtimes=showtimes,
    )
    movies_collection.insert_one(movie.to_document())
    return redirect(url_for("list_movies"))

#HU-02: Consultar ficha de una pelicula
@app.route("/movies/<movie_id>")
def movie_detail(movie_id):
    movie = get_movie(movie_id)
    now_utc = datetime.now(timezone.utc)
    showtimes = [
        showtime for showtime in get_showtimes(movie)
        if showtime["starts_at"] >= now_utc
    ]
    for showtime in showtimes:
        showtime["starts_at_local"] = showtime["starts_at"].astimezone(bolivia_timezone)
    showtimes.sort(key=lambda item: item["starts_at"])
    return render_template("movies/detail.html", movie=movie, showtimes=showtimes)


# HU-06: consultar y gestionar las funciones de una película
@app.route("/movies/<movie_id>/showtimes", methods=["GET", "POST"])
def manage_showtimes(movie_id):
    movie = get_movie(movie_id)
    if request.method == "POST":
        starts_at = parse_showtime(request.form.get("starts_at", ""))
        validate_future_showtime(starts_at)
        new_showtime = {
            "id": uuid4().hex,
            "starts_at": starts_at,
            "room": request.form.get("room", "").strip(),
        }

        def add_showtime(current_movie, showtimes):
            validate_showtime_year(starts_at, current_movie)
            showtimes.append(new_showtime)
            return showtimes

        save_showtimes(movie, add_showtime)
        return redirect(url_for("manage_showtimes", movie_id=movie_id))

    now_utc = datetime.now(timezone.utc)
    showtimes = get_showtimes(movie)
    for showtime in showtimes:
        showtime["starts_at_local"] = showtime["starts_at"].astimezone(bolivia_timezone)
        showtime["is_past"] = showtime["starts_at"] <= now_utc
    showtimes.sort(key=lambda item: item["starts_at"])
    minimum_showtime = (
        datetime.now(bolivia_timezone).replace(second=0, microsecond=0)
        + timedelta(minutes=1)
    ).strftime("%Y-%m-%dT%H:%M")
    return render_template(
        "movies/manage_showtimes.html",
        movie=movie,
        showtimes=showtimes,
        minimum_showtime=minimum_showtime,
    )


# HU-06: actualizar fecha, hora o sala de una función
@app.route("/movies/<movie_id>/showtimes/<showtime_id>", methods=["POST"])
def update_showtime(movie_id, showtime_id):
    movie = get_movie(movie_id)
    starts_at = parse_showtime(request.form.get("starts_at", ""))
    room = request.form.get("room", "").strip()

    def edit_showtime(current_movie, showtimes):
        showtime = next((item for item in showtimes if item["id"] == showtime_id), None)
        if showtime is None:
            abort(404, description="Función no encontrada.")
        if starts_at != showtime["starts_at"]:
            validate_future_showtime(starts_at)
        validate_showtime_year(starts_at, current_movie)
        showtime.update({"starts_at": starts_at, "room": room})
        return showtimes

    save_showtimes(movie, edit_showtime)
    return redirect(url_for("manage_showtimes", movie_id=movie_id))


# HU-06: eliminar una función sin eliminar la película
@app.route("/movies/<movie_id>/showtimes/<showtime_id>/delete", methods=["POST"])
def delete_showtime(movie_id, showtime_id):
    movie = get_movie(movie_id)
    def remove_showtime(_current_movie, showtimes):
        remaining = [item for item in showtimes if item["id"] != showtime_id]
        if len(remaining) == len(showtimes):
            abort(404, description="Función no encontrada.")
        return remaining

    save_showtimes(movie, remove_showtime)
    return redirect(url_for("manage_showtimes", movie_id=movie_id))


# HU-03: Editar los datos de la película
@app.route("/movies/<movie_id>/edit", methods=["GET", "POST"])
def update_movie(movie_id):
    movie = get_movie(movie_id)
    if request.method == "GET":
        return render_template("movies/edit.html", movie=movie)

    title = request.form.get("title", "").strip()
    genre = request.form.get("genre", "").strip()
    if not title or not genre:
        abort(400, description="El título y el género son obligatorios.")

    try:
        year = int(request.form.get("year", ""))
        if not 1 <= year <= 9999:
            raise ValueError
    except ValueError:
        abort(400, description="El año de estreno debe ser válido.")

    duration_text = request.form.get("duration", "").strip()
    try:
        duration = int(duration_text) if duration_text else None
        if duration is not None and duration < 1:
            raise ValueError
    except ValueError:
        abort(400, description="La duración debe ser un número entero mayor que cero.")

    bolivia = timezone(timedelta(hours=-4))
    for showtime in movie.get("showtimes", []):
        starts_at = showtime.get("starts_at") if isinstance(showtime, dict) else showtime
        if isinstance(starts_at, datetime):
            if starts_at.tzinfo is None:
                starts_at = starts_at.replace(tzinfo=timezone.utc)
            if starts_at.astimezone(bolivia).year < year:
                abort(400, description="El año de estreno no puede ser posterior a una función registrada.")

    fields = {
        "title": title,
        "genre": genre,
        "year": year,
        "synopsis": request.form.get("synopsis", "").strip(),
        "director": request.form.get("director", "").strip(),
        "duration": duration,
    }
    poster = request.files.get("poster")
    if poster:
        fields["poster_url"] = save_poster(poster, title)

    result = movies_collection.update_one({"_id": movie["_id"]}, {"$set": fields})
    if result.matched_count == 0:
        abort(404, description="Película no encontrada.")

    return redirect(url_for("list_movies"))

# HU-04 eliminar una pelicula del catalogo
@app.route("/movies/<id>/delete", methods=["GET", "POST"])
def delete_movie(id):

    if request.method == "GET":
        return render_template("movies/delete.html", movie=get_movie(id))

    try:
        movie_id = ObjectId(id)
    except InvalidId:
        abort(404, description="Película no encontrada.")

    movie = movies_collection.find_one_and_delete({"_id": movie_id})
    if movie is None:
        abort(404, description="Película no encontrada.")

    remove_uploaded_poster(movie.get("poster_url"))
    return redirect(url_for("list_movies"))

# HU-05: listar el catálogo de películas - 
#HU-07 Buscar Peliculas por Filtro y HU-08 Filtrar por género y rango de años
@app.route("/movies")
def list_movies():
    q = clean_term(request.args.get("q"))
    genre = clean_term(request.args.get("genre"))
    year_min = clean_year(request.args.get("year_min"))
    year_max = clean_year(request.args.get("year_max"))

    if year_min is not None and year_max is not None and year_min > year_max:
        abort(400, description="El año inicial no puede ser mayor que el final.")

    movies = list(
        movies_collection.find(build_query(q, genre, year_min, year_max))
        .sort([("title", 1), ("year", -1)])
    )
    genres = sorted(movies_collection.distinct("genre"))
    return render_template(
        "movies/index.html", movies=movies, genres=genres, q=q, genre=genre,
        year_min=year_min, year_max=year_max
    )

if __name__ == "__main__":
    app.run(debug=True, port=4000)
