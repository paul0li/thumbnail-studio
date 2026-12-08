"""«Mejorar»: one pass of the image engine over today's scene (ADR 0010).

What goes to the engine is the scene: background, people and the title (and
subtitle, if any) in their plain style, drawn by the browser without the frame
and the logo, with flat grey where the frame will go (ADR 0013), followed by
each person's own photo. The engine is asked to keep the show's template and
make it minimalist, bold only in the title (ADR 0014). What comes back is fitted to 1280x720, gets
the original faces put back by registration, gets the browser's overlay
(frame and logo) pasted on top, and is checked (every face restored, nobody
added, the words of the title and subtitle exactly as typed and not hidden by
the frame). A failure before the checks is the result: there is no fallback
(ADR 0006). A check that fails, a reader that cannot answer, or a face that
could not be put back does not throw the picture away: the run ends with the
picture and a warning saying what was seen, and the host decides (ADR 0015,
ADR 0016).

A run takes a minute or two, so it runs in the background and the browser
asks how it is going. Each run is a row in `improvements`, tied to the
version of the thumbnail it was made from.
"""

from __future__ import annotations

import io
import json
import logging
import secrets
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import Executor, ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, BinaryIO

import cv2
import numpy as np
from PIL import Image, ImageOps

from studio import document, faces, images, storage
from studio.config import Settings
from studio.db import Database
from studio.engine import EngineError, ImageEngine
from studio.library import Conflict, LibraryError, NotFound, now
from studio.readback import ReadbackError, Reading, TitleReader

log = logging.getLogger("studio.improve")

WIDTH, HEIGHT = faces.CANVAS
_ID_PREFIX = "imp"

# The instruction, in English for the model (ADR 0014). The host's layout is
# the show's template and stays: the title centred at the top, guests on the
# left, the host on the right, each with a thin white outline. The model makes
# it minimalist and is free only with the title's emphasis. Fixed for now; a
# later slice has Opus write it from what it sees.
PROMPT = """Edit the first image into a clean, minimalist YouTube thumbnail for a talk show.

The inputs, in order:
- Image 1, THE SCENE: the thumbnail to edit. Everything you return is this
  image, edited.
{cast}Those photos are only references for who the people are and how their faces,
glasses, hair and clothes look. Do not paste them in a second time.

The layout is the show's template and must be kept:
- The title is centred at the top.
- The guests stand on the left and the host on the right, cut off at the
  bottom edge. You may make the people somewhat bigger, keeping each on
  their side.
- Each person has a thin, crisp, solid white outline around their cutout.
  Keep it white, thin and clean, like a sticker border.
Do not swap, mirror or turn anyone, and do not move the title off the top.

Make it minimalist:
- Keep the background's place and subject, but calmer: simpler, slightly
  darker and softly out of focus, so the people and the title stand out.
- Unify the lighting on the people so they look shot in the same light.
  No rim lights, glows, flares, sparks, smoke, light rays or vignettes.
- Add nothing: no objects, props, icons, arrows, emoji, shapes, badges,
  captions, logos or extra text.

People:
- The people are always in front of the title. Where a head, hair or a
  body overlaps the title, the person covers the letters, never the other
  way round. Keep the faces themselves (eyes, nose, mouth) clear of letters,
  and keep every word readable.
- Count the people in the scene before editing and return exactly that many.
  Never drop, merge or crop anyone out to make room.
- Keep exactly the same people. Keep every face recognisable and unchanged:
  same identity, same expression, same glasses and hair. Do not beautify,
  age, restyle, turn or redraw faces. Add nobody, and do not duplicate anyone.
- Keep what they hold or have in front of them, such as a microphone.

Title:
- The title is the one place where you may be bold. Make it grab attention
  the way a top YouTube designer would: pick the one or two words that carry
  the story and make them clearly bigger, and/or highlight them, for
  example in the show's coral red (#F24B35) or a warm yellow, or as white
  letters on a solid coral red box. Short words (articles, prepositions)
  may be smaller. Keep it one centred block at the top.
- Heavy condensed sans serif, flat solid colours, with a subtle soft dark
  shadow. No gradient, texture, glow, bevel, 3D or more than two colours.
- Keep its words exactly, letter by letter, in the same order, including
  accents and Ñ: "{title}".
{subtitle}- Add no other text anywhere: no captions, no logos, no watermarks.

Reserved areas: flat grey areas of the input (for example a band across the
bottom with a round badge rising from it, and a thin border) are where the
show's frame is pasted afterwards, hiding whatever is there. Keep every
letter and every face clear of them, with a margin. Bodies and background
may run behind them. Do not reproduce the grey: fill it with background or
bodies.

Framing: keep the 16:9 landscape framing of the input.
"""

# Only when the host typed a subtitle; it goes inside the title's rules.
SUBTITLE_RULES = """- There is a second, smaller line: the subtitle. Restyle it in the same
  lettering, clearly smaller than the title, as a kicker attached to the
  title's block, readable and without covering faces.
- Keep the subtitle's words exactly, letter by letter, in the same order,
  including accents and Ñ: "{subtitle}".
"""


@dataclass(frozen=True)
class Reference:
    """One person's own photo, sent after the scene so the model knows who
    is who (ADR 0014)."""

    slot: str  # "host" or "guest"
    side: str  # "left" or "right", where they stand in the scene
    people: int  # people who count in the photo; a guest photo may show two
    png: bytes


def _count(n: int) -> str:
    words = {1: "one person", 2: "two people, side by side", 3: "three people"}
    return words.get(n, f"{n} people")


def cast_lines(references: list[Reference]) -> str:
    """The labels of the photos after the scene, one per image."""
    lines = []
    for i, ref in enumerate(references, start=2):
        who = "THE HOST" if ref.slot == "host" else "A GUEST"
        lines.append(
            f"- Image {i}, {who}: the photo placed on the {ref.side} of the scene. It\n"
            f"  shows {_count(max(1, ref.people))}. Every person in it must be in the result,\n"
            "  whole face visible.\n"
        )
    return "".join(lines)


def make_prompt(title: str, subtitle: str = "", references: list[Reference] | None = None) -> str:
    rules = SUBTITLE_RULES.format(subtitle=subtitle) if subtitle else ""
    return PROMPT.format(title=title, subtitle=rules, cast=cast_lines(references or []))


STAGES = ("engine", "faces", "checks", "frame", "done")


class Failure(Exception):
    def __init__(self, code: str, reason: str, detail: str = "") -> None:
        super().__init__(f"{code}: {detail}" if detail else code)
        self.code = code
        self.reason = reason
        self.detail = detail


class Running(Conflict):
    def __init__(self) -> None:
        super().__init__("Ya se está mejorando una miniatura. Espera a que termine.")


# --- Pictures -------------------------------------------------------------------


def fit(data: bytes) -> Image.Image:
    """Whatever the engine returns, as 1280x720 RGB: scaled to cover and
    centred, so a slightly different aspect loses a sliver of edge instead of
    gaining bars."""
    with Image.open(io.BytesIO(data)) as source:
        image = ImageOps.exif_transpose(source).convert("RGB")
    return ImageOps.fit(image, (WIDTH, HEIGHT), Image.Resampling.LANCZOS, centering=(0.5, 0.5))


def _bgr(image: Image.Image) -> np.ndarray:
    return cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)


def _pil(bgr: np.ndarray) -> Image.Image:
    return Image.fromarray(cv2.cvtColor(bgr, cv2.COLOR_BGR2RGB))


def _png(image: Image.Image) -> bytes:
    out = io.BytesIO()
    image.save(out, "PNG")
    return out.getvalue()


# Where the overlay is at least this opaque (of 255), the scene sent is grey:
# the frame will hide it, and the model sees exactly where (ADR 0013).
RESERVED_ALPHA = 16
RESERVED_GREY = (128, 128, 128)


def reserve(scene: Image.Image, overlay: Image.Image | None) -> Image.Image:
    """The scene as sent to the engine: flat grey wherever the overlay (frame
    and logo) will cover it, so nothing the viewer must see is put there."""
    scene = scene.convert("RGB")
    if overlay is None:
        return scene
    alpha = np.asarray(overlay.convert("RGBA").resize((WIDTH, HEIGHT)))[..., 3]
    pixels = np.asarray(scene).copy()
    pixels[alpha > RESERVED_ALPHA] = RESERVED_GREY
    return Image.fromarray(pixels)


def compose(restored: Image.Image, overlay: Image.Image | None) -> Image.Image:
    """The overlay (frame and logo, as the browser drew them) on top. It is
    pasted, never sent to the engine."""
    base = restored.convert("RGBA")
    if overlay is not None:
        base.alpha_composite(overlay.convert("RGBA").resize((WIDTH, HEIGHT)))
    return base.convert("RGB")


def _same_words(read: str, typed: str) -> bool:
    """The title's words, in order, letter by letter. Case is styling (the
    frontend's rule too); accents and Ñ are letters."""
    read = unicodedata.normalize("NFC", read)
    typed = unicodedata.normalize("NFC", typed)
    return document.words_match_text(document.split_words(read), typed)


def _check_text(reading: Reading, title: str, subtitle: str) -> None:
    """Every typed word is drawn, letter by letter, in order. Where the title
    ends and the subtitle starts is styling the reader may see differently,
    so the two read together, in order, also pass."""
    if _same_words(f"{reading.title} {reading.subtitle}", f"{title} {subtitle}"):
        return
    if not subtitle:
        # Text the reader took for a subtitle is not ours to check here.
        if _same_words(reading.title, title):
            return
    elif _same_words(reading.title, title) and _same_words(reading.subtitle, subtitle):
        return
    if not _same_words(reading.title, title):
        shown = " ".join(reading.title.split())
        raise Failure(
            "title_changed",
            f"La IA cambió el título: en la imagen se lee «{shown}»."
            if shown
            else "La IA quitó el título de la imagen.",
            reading.notes,
        )
    shown = " ".join(reading.subtitle.split())
    raise Failure(
        "subtitle_changed",
        f"La IA cambió el subtítulo: en la imagen se lee «{shown}»."
        if shown
        else "La IA quitó el subtítulo de la imagen.",
        reading.notes,
    )


# --- What the document says -------------------------------------------------


def _media(settings: Settings, src: str) -> Image.Image:
    prefix = "/api/files/"
    relative = src[len(prefix) :] if src.startswith(prefix) else ""
    if not storage.is_relative_path(relative):
        raise Failure("bad_document", "Una foto de la miniatura no se encontró.", src)
    path = settings.media_dir / relative
    if not path.exists():
        raise Failure("bad_document", "Una foto de la miniatura no se encontró.", src)
    with Image.open(path) as image:
        image.load()
        return image.copy()


def placements(settings: Settings, doc: dict) -> list[faces.Placement]:
    """The people, in drawing order, as the canvas places them."""
    found = []
    for layer in doc["layers"]:
        if layer["kind"] != "person":
            continue
        photo = layer["photo"]
        found.append(
            faces.Placement(
                layer_id=layer["id"],
                image=_media(settings, photo["src"]),
                x=float(layer["x"]),
                y=float(layer["y"]),
                scale=float(layer["scale"]),
                width=float(photo["width"]),
                height=float(photo["height"]),
                flip_x=bool(layer.get("flipX")),
            )
        )
    return found


# How big a person's photo is sent as a reference, on its longer side.
REFERENCE_SIZE = 1024


def person_references(
    doc: dict, people: list[faces.Placement], found: list[faces.SceneFace]
) -> list[Reference]:
    """The guests from left to right, then the host: each person's own photo
    as a reference, with where they stand and how many people in it count:
    faces hidden under another layer and bystanders do not. A photo with no
    face that counts (pushed off the canvas, say) is not sent: the engine is
    told to keep everyone in the references, and would draw them anew."""
    by_id = {p.layer_id: p for p in people}
    layers = [layer for layer in doc["layers"] if layer["kind"] == "person"]
    layers.sort(key=lambda layer: (layer.get("slot") == "host", float(layer["x"])))
    references = []
    for layer in layers:
        placement = by_id[layer["id"]]
        counted = sum(1 for f in found if f.layer_id == layer["id"] and f.protected)
        if not counted:
            continue
        image = placement.image.copy()
        image.thumbnail((REFERENCE_SIZE, REFERENCE_SIZE))
        references.append(
            Reference(
                slot="host" if layer.get("slot") == "host" else "guest",
                side="left" if placement.x < WIDTH / 2 else "right",
                # Only the faces that matter: a passer-by at the photo's edge,
                # counted here, is a person the engine is told to keep.
                people=counted,
                png=_png(image),
            )
        )
    return references


def _who(doc: dict, layer_id: str) -> str:
    for layer in doc["layers"]:
        if layer["id"] == layer_id:
            return "del conductor" if layer.get("slot") == "host" else "de un invitado"
    return "de una persona"


# --- The table ----------------------------------------------------------------


def _new_id() -> str:
    return f"{_ID_PREFIX}{int(time.time() * 1000):012x}{secrets.token_hex(5)}"


def as_json(row) -> dict:
    return {
        "id": row["id"],
        "thumbnail_id": row["thumbnail_id"],
        "version": row["version"],
        "status": row["status"],
        "stage": row["stage"],
        "failure": row["failure"],
        "reason": row["reason"],
        # A finished picture whose checks failed: shown with this, never alone.
        "warning": row["reason"] if row["status"] == "ready" else None,
        "final_url": f"/api/files/{row['final_path']}" if row["final_path"] else None,
        "created_at": row["created_at"],
        "finished_at": row["finished_at"],
        "chosen": row["chosen_at"] is not None,
    }


def get(db: Database, improvement_id: str) -> dict:
    with db.connection() as conn:
        row = conn.execute("SELECT * FROM improvements WHERE id = ?", (improvement_id,)).fetchone()
    if row is None:
        raise NotFound("Esa mejora no existe.")
    return as_json(row)


def latest(conn, thumbnail_id: str) -> dict | None:
    row = conn.execute(
        """SELECT * FROM improvements WHERE thumbnail_id = ?
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (thumbnail_id,),
    ).fetchone()
    return as_json(row) if row else None


def kept(conn, thumbnail_id: str) -> dict | None:
    """The thumbnail's improved picture: the final picture of its latest run
    that ended well, chosen with «Usar esta» or not. A later run that fails
    does not take it away, and neither does downloading her own. A picture
    that came with a warning is hers only once she uses it (ADR 0015)."""
    row = conn.execute(
        """SELECT * FROM improvements
           WHERE thumbnail_id = ? AND status = 'ready' AND final_path IS NOT NULL
             AND (failure IS NULL OR chosen_at IS NOT NULL)
           ORDER BY created_at DESC, id DESC LIMIT 1""",
        (thumbnail_id,),
    ).fetchone()
    if row is None:
        return None
    return {
        "id": row["id"],
        "version": row["version"],
        "url": f"/api/files/{row['final_path']}",
        "finished_at": row["finished_at"],
        "chosen": row["chosen_at"] is not None,
    }


def interrupted(db: Database) -> int:
    """Runs left `running` by a server that stopped. They will never finish."""
    with db.transaction() as conn:
        cursor = conn.execute(
            """UPDATE improvements SET status = 'failed', failure = 'interrupted',
                   reason = ?, finished_at = ? WHERE status = 'running'""",
            ("El servidor se reinició mientras se mejoraba la miniatura.", now()),
        )
    return cursor.rowcount


def _update(db: Database, improvement_id: str, **values: Any) -> None:
    columns = ", ".join(f"{k} = ?" for k in values)
    with db.transaction() as conn:
        conn.execute(
            f"UPDATE improvements SET {columns} WHERE id = ?", (*values.values(), improvement_id)
        )


# --- The run --------------------------------------------------------------------


@dataclass
class Pipeline:
    db: Database
    settings: Settings
    engine: ImageEngine
    reader: TitleReader
    detector: faces.Detector | None = None
    # Where runs happen. One at a time: the engine is slow and paid for, and
    # the host makes one thumbnail at a time.
    executor: Executor = field(default_factory=lambda: ThreadPoolExecutor(max_workers=1))
    prompt: Callable[..., str] = make_prompt

    def _store(self, data: bytes, image_format: str = "PNG") -> str:
        _, relative = storage.store_bytes(
            data, media_dir=self.settings.media_dir, image_format=image_format
        )
        return relative

    def _picture(self, stream: BinaryIO, *, overlay: bool) -> tuple[str, Image.Image]:
        """An upload from the browser: a 1280x720 PNG, stored by its hash."""
        try:
            temp, sha, _ = storage.spool(
                stream, media_dir=self.settings.media_dir, max_bytes=self.settings.max_upload_bytes
            )
        except storage.TooLarge as exc:
            raise LibraryError("Esa imagen pesa demasiado.") from exc
        try:
            info = images.inspect(temp, self.settings.max_image_pixels)
        except (images.NotAnImage, images.UnsupportedFormat, images.TooManyPixels) as exc:
            temp.unlink(missing_ok=True)
            raise LibraryError("Eso no parece una imagen.") from exc
        except BaseException:
            temp.unlink(missing_ok=True)
            raise
        if (info.format, info.width, info.height) != ("PNG", WIDTH, HEIGHT):
            temp.unlink(missing_ok=True)
            raise LibraryError("La escena tiene que ser un PNG de 1280×720.")
        if overlay and not info.has_alpha:
            temp.unlink(missing_ok=True)
            raise LibraryError("El marco tiene que venir con transparencia.")
        relative = storage.relative_path(sha, info.format)
        path = storage.commit(temp, media_dir=self.settings.media_dir, relative=relative)
        with Image.open(path) as image:
            image.load()
            return relative, image.copy()

    def start(
        self,
        thumbnail_id: str,
        version: int,
        scene: BinaryIO,
        overlay: BinaryIO | None,
    ) -> dict:
        """Records a run for `version` and starts it. The engine not being set
        up is a failure like any other, recorded and shown, not a 500."""
        from studio import thumbnails  # thumbnails reads this module's table

        doc = thumbnails.document_at(self.db, thumbnail_id, version)
        scene_path, _ = self._picture(scene, overlay=False)
        overlay_path = self._picture(overlay, overlay=True)[0] if overlay else None
        improvement_id = _new_id()
        stamp = now()
        with self.db.transaction() as conn:
            busy = conn.execute(
                "SELECT 1 FROM improvements WHERE status = 'running' LIMIT 1"
            ).fetchone()
            if busy:
                raise Running()
            conn.execute(
                """INSERT INTO improvements (id, thumbnail_id, version, status, stage, engine,
                       model, scene_path, overlay_path, created_at)
                   VALUES (?, ?, ?, 'running', 'engine', ?, ?, ?, ?, ?)""",
                (
                    improvement_id,
                    thumbnail_id,
                    version,
                    self.engine.name,
                    getattr(self.engine, "model", None),
                    scene_path,
                    overlay_path,
                    stamp,
                ),
            )
        if not self.engine.configured:
            self._fail(
                improvement_id,
                Failure(
                    "not_configured",
                    "La mejora no está configurada en este equipo: falta la clave del servicio "
                    "de imágenes (OPENAI_API_KEY).",
                ),
                {},
            )
        else:
            self.executor.submit(self._run_logged, improvement_id, doc)
        return get(self.db, improvement_id)

    def _run_logged(self, improvement_id: str, doc: dict) -> None:
        report: dict = {}
        try:
            self.run(improvement_id, doc, report)
        except Failure as failure:
            self._fail(improvement_id, failure, report)
        except Exception as exc:
            log.exception(
                "improvement crashed", exc_info=exc, extra={"improvement": improvement_id}
            )
            self._fail(
                improvement_id,
                Failure("crashed", "Algo salió mal en el servidor mientras se mejoraba."),
                report,
            )

    def _fail(self, improvement_id: str, failure: Failure, report: dict) -> None:
        log.warning(
            "improvement failed",
            extra={"improvement": improvement_id, "failure": failure.code, "why": failure.detail},
        )
        report["failure"] = {"code": failure.code, "detail": failure.detail}
        _update(
            self.db,
            improvement_id,
            status="failed",
            failure=failure.code,
            reason=failure.reason,
            report=json.dumps(report, ensure_ascii=False),
            finished_at=now(),
        )

    def run(self, improvement_id: str, doc: dict, report: dict) -> None:
        with self.db.connection() as conn:
            row = conn.execute(
                "SELECT * FROM improvements WHERE id = ?", (improvement_id,)
            ).fetchone()
        with Image.open(self.settings.media_dir / row["scene_path"]) as image:
            scene_image = image.convert("RGB")
        overlay = None
        if row["overlay_path"]:
            with Image.open(self.settings.media_dir / row["overlay_path"]) as image:
                overlay = image.convert("RGBA")
        # What the engine sees: the scene, grey where the frame will be.
        scene_image = reserve(scene_image, overlay)
        scene_png = _png(scene_image)
        report["sent_scene"] = self._store(scene_png)
        title = document.title_text(doc)
        subtitle = document.subtitle_text(doc)

        # Where the faces are, from the layers, before spending anything.
        people = placements(self.settings, doc)
        found = faces.faces_in_layers(people, self.detector)
        report["faces"] = [f.as_json() for f in found]

        # Each person's own photo goes after the scene, labelled in the prompt.
        references = person_references(doc, people, found)
        report["references"] = [
            {"slot": r.slot, "side": r.side, "people": r.people} for r in references
        ]

        try:
            result = self.engine.edit(
                scene_png,
                self.prompt(title, subtitle, references),
                [r.png for r in references],
            )
        except EngineError as exc:
            raise Failure(exc.code, exc.reason, exc.detail) from None
        report["engine"] = result.info
        try:
            fitted = fit(result.data)
        except (OSError, ValueError, Image.DecompressionBombError) as exc:
            raise Failure(
                "bad_response",
                "El servicio de imágenes devolvió algo que no es una imagen.",
                str(exc),
            ) from None
        raw, raw_format = _as_stored(result.data)
        _update(self.db, improvement_id, raw_path=self._store(raw, raw_format), stage="faces")

        scene_bgr = _bgr(scene_image)
        restored = faces.restore(scene_bgr, _bgr(fitted), found, people)
        report["restored"] = [r.as_json() for r in restored.registrations]
        # A face that could not be put back is the model's drawing: the host
        # sees it with a warning and decides (ADR 0016).
        report["unrestored"] = [
            {**exc.face.as_json(), "why": exc.reason} for exc in restored.unrestored
        ]
        unrestored = _unrestored_warnings(doc, restored.unrestored)
        extra = faces.extra_faces(
            scene_bgr, restored.image, found, restored.registrations, self.detector
        )
        report["extra_faces"] = [e.as_json() for e in extra]
        restored_image = _pil(restored.image)
        restored_png = _png(restored_image)
        _update(self.db, improvement_id, restored_path=self._store(restored_png), stage="checks")

        # The checks warn, they do not discard: the host sees the picture and
        # what the check saw, and decides (ADR 0015).
        final_png = _png(compose(restored_image, overlay))
        warnings = unrestored + self._checks(scene_png, final_png, extra, title, subtitle, report)
        if warnings:
            report["warnings"] = [{"code": w.code, "detail": w.detail} for w in warnings]
            log.warning(
                "improvement checks failed",
                extra={"improvement": improvement_id, "failure": [w.code for w in warnings]},
            )

        _update(self.db, improvement_id, stage="frame")
        final_path = self._store(final_png)
        _update(
            self.db,
            improvement_id,
            final_path=final_path,
            status="ready",
            stage="done",
            failure=",".join(w.code for w in warnings) or None,
            reason=" ".join(w.reason for w in warnings) or None,
            report=json.dumps(report, ensure_ascii=False, default=str),
            finished_at=now(),
        )

    def _checks(
        self,
        scene_png: bytes,
        final_png: bytes,
        extra: list,
        title: str,
        subtitle: str,
        report: dict,
    ) -> list[Failure]:
        """What is wrong with the final picture, as far as the checks can tell.
        The text is read with the frame on: a word the frame hides is a word
        the viewer does not see."""
        added = Failure(
            "added_person",
            "La IA agregó una persona que no estaba en la miniatura.",
            f"{len(extra)} faces",
        )
        warnings = [added] if extra else []
        try:
            reading = self.reader.read(scene_png, final_png)
        except ReadbackError as exc:
            warnings.append(
                Failure(
                    f"readback_{exc.code}",
                    f"{exc.reason} No se revisaron el título ni las personas.",
                    exc.detail,
                )
            )
            return warnings
        report["reading"] = reading.as_json()
        if reading.added_people and not extra:
            warnings.append(
                Failure(
                    "added_person",
                    "La IA agregó una persona que no estaba en la miniatura.",
                    reading.notes,
                )
            )
        try:
            _check_text(reading, title, subtitle)
        except Failure as failure:
            warnings.append(failure)
        return warnings


def _unrestored_warnings(doc: dict, unrestored: list) -> list[Failure]:
    """One warning per person whose face could not be put back."""
    warnings: dict[str, Failure] = {}
    for exc in unrestored:
        who = _who(doc, exc.face.layer_id)
        if who in warnings:
            continue
        warnings[who] = Failure(
            "face_not_restored",
            f"No se pudo devolver la cara original {who}: la que se ve la dibujó la IA.",
            exc.reason,
        )
    return list(warnings.values())


def _as_stored(data: bytes) -> tuple[bytes, str]:
    """The engine's bytes as they came, if they are a format the media store
    serves; otherwise the same picture as PNG."""
    with Image.open(io.BytesIO(data)) as image:
        if image.format in storage.EXTENSIONS:
            return data, image.format
        return _png(image), "PNG"
