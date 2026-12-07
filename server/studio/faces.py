"""Faces: where they are in the layers, and putting the originals back onto an
image model's result (ADR 0010).

The image model reframes: people come back moved and rescaled, so pasting a
face at its old place would show it twice. Each face is registered instead:
features inside the face in the scene that went to the model are matched
against the result, a similarity transform (move, scale, a little rotation) is
fitted with RANSAC, and the original face is warped by it, its colour matched
to the result's light, and pasted inside a feathered ellipse. The core of the
face is always pasted; around it (hair, the top of the forehead) the original
goes only where the result still shows roughly the same thing, so a title the
model drew over the hair stays in front of it.

What is pasted comes from the person's own photo, at its full resolution,
never from the composed scene: the scene has the plain title and whatever else sits around a head,
and the model usually moves those. Pasting the scene's pixels would leave a
faded copy of the old title over the new one.

A face that cannot be registered confidently is not pasted approximately: it
is left as the model drew it and reported, so the host sees the picture with
a warning and decides (ADR 0016).

Face boxes come from the layers, not from looking at the composed scene: each
person's cutout is searched for faces, and the boxes are mapped through the
layer's placement in the design document. A face hidden under another layer
is not protected (there is nothing of it to protect), and is reported as such.
Neither is a bystander: a face cut by the edge of its photo or of the canvas
that is clearly smaller than the main face of its layer, such as a passer-by
at the side of a news photo.

The detector is YuNet (MIT, vendored in `models/`), through OpenCV.
"""

from __future__ import annotations

import math
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path

import cv2
import numpy as np
from PIL import Image

CANVAS = (1280, 720)
MODEL = Path(__file__).parent / "models" / "face_detection_yunet_2023mar.onnx"

# A face shorter than this on the canvas is too small to matter at feed size
# and too small to register.
MIN_FACE_HEIGHT = 36
# A face with less than this much of its box visible is under another layer.
MIN_VISIBLE = 0.6
# A face cut by an edge and shorter than this share of the largest face of
# its layer is a bystander, not someone in the episode.
BYSTANDER_RELATIVE_HEIGHT = 0.75
# Detection score for a face in a cutout (a photo of a real person).
CUTOUT_SCORE = 0.7

# Registration: what "confidently" means. Measured on real engine outputs,
# where good registrations have dozens of inliers. Asked to recompose boldly
# (ADR 0013), the model enlarges faces up to about 2.2 times; the original is
# then drawn from the photo's full resolution.
MIN_MATCHES = 12
MIN_INLIERS = 10
MIN_INLIER_RATIO = 0.3
SCALE_RANGE = (0.6, 2.6)
# Structural agreement between the warped original face and what the model
# drew there (correlation of gradients inside the face).
MIN_AGREEMENT = 0.35
COLOUR_STRENGTH = 0.8
# Around the core of a face, a pixel of the result whose colour is this far
# (Lab, 8-bit scale) from the original's shows something else, such as a
# letter, and is kept. Hair redrawn by the model stays well under it.
OTHER_DISTANCE = 45.0
# How far around such a pixel the result is also kept, as a share of the face
# height: enough to keep the dark outline of the letters.
OTHER_GROW = 0.06


@dataclass(frozen=True)
class Box:
    x0: float
    y0: float
    x1: float
    y1: float

    @property
    def width(self) -> float:
        return self.x1 - self.x0

    @property
    def height(self) -> float:
        return self.y1 - self.y0

    @property
    def area(self) -> float:
        return max(0.0, self.width) * max(0.0, self.height)

    @property
    def centre(self) -> tuple[float, float]:
        return ((self.x0 + self.x1) / 2, (self.y0 + self.y1) / 2)

    def grow(self, left: float, top: float, right: float, bottom: float) -> Box:
        """Grows by fractions of the box's own size on each side."""
        w, h = self.width, self.height
        return Box(self.x0 - w * left, self.y0 - h * top, self.x1 + w * right, self.y1 + h * bottom)

    def clip(self, width: int, height: int) -> Box:
        return Box(
            max(0.0, self.x0),
            max(0.0, self.y0),
            min(float(width), self.x1),
            min(float(height), self.y1),
        )

    def iou(self, other: Box) -> float:
        inter = Box(
            max(self.x0, other.x0),
            max(self.y0, other.y0),
            min(self.x1, other.x1),
            min(self.y1, other.y1),
        )
        if inter.width <= 0 or inter.height <= 0:
            return 0.0
        return inter.area / (self.area + other.area - inter.area)

    def overlap(self, other: Box) -> float:
        """The share of this box covered by `other`."""
        inter = Box(
            max(self.x0, other.x0),
            max(self.y0, other.y0),
            min(self.x1, other.x1),
            min(self.y1, other.y1),
        )
        if inter.width <= 0 or inter.height <= 0 or self.area == 0:
            return 0.0
        return inter.area / self.area

    def transformed(self, matrix: np.ndarray) -> Box:
        corners = np.array(
            [
                [self.x0, self.y0, 1],
                [self.x1, self.y0, 1],
                [self.x0, self.y1, 1],
                [self.x1, self.y1, 1],
            ]
        )
        points = corners @ matrix.T
        return Box(points[:, 0].min(), points[:, 1].min(), points[:, 0].max(), points[:, 1].max())

    def as_list(self) -> list[int]:
        return [round(self.x0), round(self.y0), round(self.x1), round(self.y1)]


@dataclass(frozen=True)
class Detection:
    box: Box
    score: float


# --- Detection ---------------------------------------------------------------

# `detect(bgr, min_score)`; replaced in tests, where there are no real faces.
Detector = Callable[[np.ndarray, float], list[Detection]]


@cache
def _detector() -> cv2.FaceDetectorYN:
    return cv2.FaceDetectorYN.create(str(MODEL), "", (320, 320), 0.5, 0.3, 5000)


def detect(bgr: np.ndarray, min_score: float = 0.5) -> list[Detection]:
    """Faces in an image, any size. Detection runs at most 1280 px wide (YuNet
    finds faces of every size at that scale) and boxes come back in the
    image's own pixels."""
    height, width = bgr.shape[:2]
    factor = min(1.0, 1280 / max(width, height))
    image = bgr
    if factor < 1:
        image = cv2.resize(
            bgr, (round(width * factor), round(height * factor)), interpolation=cv2.INTER_AREA
        )
    detector = _detector()
    detector.setInputSize((image.shape[1], image.shape[0]))
    detector.setScoreThreshold(min_score)
    _, faces = detector.detect(image)
    if faces is None:
        return []
    found = []
    for row in faces:
        x, y, w, h = (float(v) / factor for v in row[:4])
        found.append(Detection(Box(x, y, x + w, y + h), float(row[14])))
    return found


# --- Faces in the layers -----------------------------------------------------


@dataclass(frozen=True)
class Placement:
    """A person layer as the canvas draws it: the photo stretched to
    `width` x `height`, centred on (`x`, `y`), scaled, maybe mirrored."""

    layer_id: str
    image: Image.Image
    x: float
    y: float
    scale: float
    width: float
    height: float
    flip_x: bool

    def to_canvas(self, px: float, py: float) -> tuple[float, float]:
        """A point in the photo's own pixels, on the canvas."""
        u = px * self.width / self.image.width - self.width / 2
        v = py * self.height / self.image.height - self.height / 2
        if self.flip_x:
            u = -u
        return (self.x + u * self.scale, self.y + v * self.scale)

    def box_to_canvas(self, box: Box) -> Box:
        ax, ay = self.to_canvas(box.x0, box.y0)
        bx, by = self.to_canvas(box.x1, box.y1)
        return Box(min(ax, bx), min(ay, by), max(ax, bx), max(ay, by))

    def on_canvas(self) -> tuple[np.ndarray, np.ndarray]:
        """This layer drawn alone on the canvas: its pixels (BGR) and its
        coverage, 0..1."""
        w = max(1, round(self.width * self.scale))
        h = max(1, round(self.height * self.scale))
        photo = self.image.convert("RGBA").resize((w, h), Image.Resampling.BILINEAR)
        if self.flip_x:
            photo = photo.transpose(Image.Transpose.FLIP_LEFT_RIGHT)
        canvas = Image.new("RGBA", CANVAS, (0, 0, 0, 0))
        canvas.paste(photo, (round(self.x - w / 2), round(self.y - h / 2)))
        pixels = np.asarray(canvas)
        bgr = cv2.cvtColor(np.ascontiguousarray(pixels[..., :3]), cv2.COLOR_RGB2BGR)
        return bgr, pixels[..., 3].astype(np.float32) / 255

    def photo_matrix(self) -> np.ndarray:
        """2x3: the photo's own pixels to the canvas, as `to_canvas`."""
        sx = self.scale * self.width / self.image.width
        sy = self.scale * self.height / self.image.height
        if self.flip_x:
            return np.float64(
                [
                    [-sx, 0, self.x + self.scale * self.width / 2],
                    [0, sy, self.y - self.scale * self.height / 2],
                ]
            )
        return np.float64(
            [
                [sx, 0, self.x - self.scale * self.width / 2],
                [0, sy, self.y - self.scale * self.height / 2],
            ]
        )

    def alpha_on_canvas(self) -> np.ndarray:
        """This layer's coverage of the canvas, 0..1."""
        return self.on_canvas()[1]


@dataclass(frozen=True)
class SceneFace:
    layer_id: str
    # The detector's box, on the canvas.
    box: Box
    # How much of it is not under a layer above and is on the canvas.
    visible: float
    # Cut by an edge and small beside the main face of its layer.
    bystander: bool = False

    @property
    def protected(self) -> bool:
        return (
            self.visible >= MIN_VISIBLE
            and self.box.height >= MIN_FACE_HEIGHT
            and not self.bystander
        )

    def as_json(self) -> dict:
        return {
            "layer": self.layer_id,
            "box": self.box.as_list(),
            "visible": round(self.visible, 2),
            "bystander": self.bystander,
            "protected": self.protected,
        }


def _on_grey(image: Image.Image) -> np.ndarray:
    """A cutout on mid grey, as OpenCV's BGR. The detector never saw
    transparency; grey is the least surprising background for it."""
    rgba = image.convert("RGBA")
    base = Image.new("RGBA", rgba.size, (128, 128, 128, 255))
    base.alpha_composite(rgba)
    return cv2.cvtColor(np.asarray(base.convert("RGB")), cv2.COLOR_RGB2BGR)


def faces_in_layers(people: list[Placement], detector: Detector | None = None) -> list[SceneFace]:
    """Every face in the people's cutouts, on the canvas, with how visible it
    is. `people` are in drawing order: a later one covers an earlier one."""
    detector = detector or detect
    coverage = [p.alpha_on_canvas() for p in people]
    found: list[SceneFace] = []
    for i, person in enumerate(people):
        above = _above(coverage, i)
        detections = detector(_on_grey(person.image), CUTOUT_SCORE)
        tallest = max((d.box.height for d in detections), default=0.0)
        for detection in detections:
            box = person.box_to_canvas(detection.box)
            cut = _cut(detection.box, person.image.size) or _cut(box, CANVAS)
            small = detection.box.height < BYSTANDER_RELATIVE_HEIGHT * tallest
            found.append(SceneFace(person.layer_id, box, _visible(box, above), cut and small))
    return found


def _cut(box: Box, size: tuple[int, int]) -> bool:
    """Whether `box` reaches past the edges of a picture of `size`."""
    width, height = size
    return box.x0 < 0 or box.y0 < 0 or box.x1 > width or box.y1 > height


def _above(coverage: list[np.ndarray], i: int) -> np.ndarray:
    """How much of the canvas the layers drawn after layer `i` cover, 0..1."""
    above = np.zeros(CANVAS[::-1], np.float32)
    for later in coverage[i + 1 :]:
        above = np.maximum(above, later)
    return above


def visible_layers(people: list[Placement]) -> dict[str, tuple[np.ndarray, np.ndarray]]:
    """Each person as drawn alone on the canvas: pixels (BGR) and how much of
    them shows, 0..1, which is their own coverage less what later people
    cover. `people` are in drawing order."""
    drawn = [p.on_canvas() for p in people]
    coverage = [alpha for _, alpha in drawn]
    return {
        person.layer_id: (pixels, coverage[i] * (1 - _above(coverage, i)))
        for i, (person, (pixels, _)) in enumerate(zip(people, drawn, strict=True))
    }


def _visible(box: Box, above: np.ndarray) -> float:
    if box.area == 0:
        return 0.0
    on = box.clip(*CANVAS)
    if on.width <= 0 or on.height <= 0:
        return 0.0
    x0, y0, x1, y1 = (round(v) for v in (on.x0, on.y0, on.x1, on.y1))
    covered = float(above[y0:y1, x0:x1].sum()) if x1 > x0 and y1 > y0 else 0.0
    return max(0.0, (on.area - covered) / box.area)


# --- Restoring ---------------------------------------------------------------


class FaceNotRestored(Exception):
    def __init__(self, face: SceneFace, reason: str) -> None:
        super().__init__(f"{face.layer_id} {face.box.as_list()}: {reason}")
        self.face = face
        self.reason = reason


@dataclass(frozen=True)
class Registration:
    face: SceneFace
    # 2x3: scene coordinates to result coordinates.
    matrix: np.ndarray
    matches: int
    inliers: int
    agreement: float

    @property
    def scale(self) -> float:
        return float(math.hypot(self.matrix[0, 0], self.matrix[0, 1]))

    @property
    def box_in_result(self) -> Box:
        return self.face.box.transformed(self.matrix)

    def as_json(self) -> dict:
        dx, dy = self.matrix[0, 2], self.matrix[1, 2]
        return {
            **self.face.as_json(),
            "in_result": self.box_in_result.as_list(),
            "matches": self.matches,
            "inliers": self.inliers,
            "scale": round(self.scale, 3),
            "shift": [round(float(dx)), round(float(dy))],
            "agreement": round(self.agreement, 2),
        }


@dataclass
class Restored:
    image: np.ndarray
    registrations: list[Registration] = field(default_factory=list)
    # Protected faces that could not be registered, left as the model drew them.
    unrestored: list[FaceNotRestored] = field(default_factory=list)


def _restore_region(face: SceneFace) -> Box:
    """What gets pasted: the detector's box (brows to chin) grown to take in
    the forehead, the hair line and the jaw, and hardly below the chin: what
    is under it (a microphone, a hand) may have moved differently."""
    return face.box.grow(0.18, 0.45, 0.18, 0.06)


def _core_region(face: SceneFace) -> Box:
    """The part of a face that is always pasted, whatever the model drew over
    it: eyes, nose and mouth, inside the detector's box. The rest (forehead,
    hair, the cheeks' edge) is pasted only where the result still shows the
    face, so letters over the forehead stay, and so does the model's
    background where the face it drew is a little narrower or wider."""
    return face.box.grow(-0.08, -0.1, -0.08, 0.0)


def _pasteable(
    original: np.ndarray,
    result: np.ndarray,
    face: SceneFace,
    reg: Registration,
    feather: float,
) -> np.ndarray:
    """Where the original may be pasted: the core of the face always; around
    it (the hair, the top of the forehead), only where the result still shows
    roughly the same thing. Where the model drew something else there, such as
    the title it moved down onto the hair, the result is kept, so the text
    stays in front of the head instead of turning see-through."""
    height, width = result.shape[:2]
    core = cv2.warpAffine(
        _ellipse(_core_region(face), (height, width)), reg.matrix, (width, height)
    )
    core = cv2.GaussianBlur(core, (0, 0), max(1.0, feather / 2))
    smooth = max(1.0, 0.01 * face.box.height * reg.scale)
    a = cv2.cvtColor(cv2.GaussianBlur(original, (0, 0), smooth), cv2.COLOR_BGR2LAB)
    b = cv2.cvtColor(cv2.GaussianBlur(result, (0, 0), smooth), cv2.COLOR_BGR2LAB)
    distance = np.linalg.norm(a.astype(np.float32) - b.astype(np.float32), axis=2)
    other = (distance > OTHER_DISTANCE).astype(np.uint8)
    # Take in the dark outline around letters, which is close to dark hair.
    grow = max(1, round(OTHER_GROW * face.box.height * reg.scale))
    other = cv2.dilate(other, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * grow + 1,) * 2))
    other = cv2.GaussianBlur(other.astype(np.float32), (0, 0), max(1.0, grow / 2))
    return np.maximum(core, 1 - other)


def _feature_region(face: SceneFace) -> Box:
    """Where features are looked for: the face and its surroundings (hair,
    glasses, collar), which register more robustly than skin alone."""
    return face.box.grow(0.45, 0.6, 0.45, 0.35)


def _ellipse(box: Box, shape: tuple[int, int]) -> np.ndarray:
    mask = np.zeros(shape, np.float32)
    cx, cy = box.centre
    cv2.ellipse(
        mask,
        (round(cx), round(cy)),
        (max(1, round(box.width * 0.48)), max(1, round(box.height * 0.5))),
        0,
        0,
        360,
        1.0,
        -1,
    )
    return mask


def _match_colour(face: np.ndarray, reference: np.ndarray, mask: np.ndarray) -> np.ndarray:
    """Per-channel mean and spread in Lab, measured inside the mask, moved
    most of the way towards the result's: the face takes the new light."""
    a = cv2.cvtColor(face, cv2.COLOR_BGR2LAB).astype(np.float32)
    b = cv2.cvtColor(reference, cv2.COLOR_BGR2LAB).astype(np.float32)
    inside = mask > 0.5
    if inside.sum() < 16:
        return face
    for c in range(3):
        ma, sa = a[..., c][inside].mean(), a[..., c][inside].std() + 1e-3
        mb, sb = b[..., c][inside].mean(), b[..., c][inside].std() + 1e-3
        moved = (a[..., c] - ma) * (sb / sa) + mb
        a[..., c] = a[..., c] * (1 - COLOUR_STRENGTH) + moved * COLOUR_STRENGTH
    return cv2.cvtColor(np.clip(a, 0, 255).astype(np.uint8), cv2.COLOR_LAB2BGR)


def _gradients(gray: np.ndarray) -> np.ndarray:
    gx = cv2.Sobel(gray, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(gray, cv2.CV_32F, 0, 1, ksize=3)
    return cv2.GaussianBlur(cv2.magnitude(gx, gy), (0, 0), 2)


def _agreement(a: np.ndarray, b: np.ndarray, mask: np.ndarray) -> float:
    """Correlation of the gradients of two images inside a mask: about 1 when
    they show the same face in the same place, about 0 when not."""
    inside = mask > 0.5
    if inside.sum() < 64:
        return 0.0
    ga = _gradients(cv2.cvtColor(a, cv2.COLOR_BGR2GRAY))[inside]
    gb = _gradients(cv2.cvtColor(b, cv2.COLOR_BGR2GRAY))[inside]
    ga, gb = ga - ga.mean(), gb - gb.mean()
    denominator = float(np.sqrt((ga * ga).sum() * (gb * gb).sum()))
    return float((ga * gb).sum() / denominator) if denominator > 0 else 0.0


def register(
    scene: np.ndarray,
    result: np.ndarray,
    face: SceneFace,
    result_features: tuple | None = None,
) -> Registration:
    """Where `face` from the scene went in the result. Raises FaceNotRestored
    when that cannot be said confidently."""
    height, width = scene.shape[:2]
    sift = cv2.SIFT_create(4000)
    if result_features is None:
        result_features = sift.detectAndCompute(cv2.cvtColor(result, cv2.COLOR_BGR2GRAY), None)
    result_points, result_descriptors = result_features
    region = _feature_region(face).clip(width, height)
    mask = np.zeros((height, width), np.uint8)
    mask[round(region.y0) : round(region.y1), round(region.x0) : round(region.x1)] = 255
    points, descriptors = sift.detectAndCompute(cv2.cvtColor(scene, cv2.COLOR_BGR2GRAY), mask)
    if descriptors is None or result_descriptors is None or len(points) < 2:
        raise FaceNotRestored(face, "no features")
    pairs = [
        m
        for m, n in (
            p for p in cv2.BFMatcher().knnMatch(descriptors, result_descriptors, k=2) if len(p) == 2
        )
        if m.distance < 0.75 * n.distance
    ]
    if len(pairs) < MIN_MATCHES:
        raise FaceNotRestored(face, f"{len(pairs)} matches")
    source = np.float32([points[m.queryIdx].pt for m in pairs])
    target = np.float32([result_points[m.trainIdx].pt for m in pairs])
    matrix, inliers = cv2.estimateAffinePartial2D(
        source, target, method=cv2.RANSAC, ransacReprojThreshold=4
    )
    if matrix is None or inliers is None:
        raise FaceNotRestored(face, "no transform")
    count = int(inliers.sum())
    if count < MIN_INLIERS or count / len(pairs) < MIN_INLIER_RATIO:
        raise FaceNotRestored(face, f"{count}/{len(pairs)} inliers")
    scale = float(math.hypot(matrix[0, 0], matrix[0, 1]))
    if not SCALE_RANGE[0] <= scale <= SCALE_RANGE[1]:
        raise FaceNotRestored(face, f"scale {scale:.2f}")
    moved = face.box.transformed(matrix)
    cx, cy = moved.centre
    if not (0 <= cx <= width and 0 <= cy <= height):
        raise FaceNotRestored(face, "moved off the canvas")
    warped = cv2.warpAffine(scene, matrix, (width, height), flags=cv2.INTER_LINEAR)
    agreement = _agreement(warped, result, _ellipse(moved, (height, width)))
    if agreement < MIN_AGREEMENT:
        raise FaceNotRestored(face, f"agreement {agreement:.2f}")
    return Registration(face, matrix, len(pairs), count, agreement)


def _then(second: np.ndarray, first: np.ndarray) -> np.ndarray:
    """2x3 affine `first`, then `second`."""
    a = np.vstack([first, [0, 0, 1]])
    b = np.vstack([second, [0, 0, 1]])
    return (b @ a)[:2]


def _warp_photo(person: Placement, matrix: np.ndarray, size: tuple[int, int]) -> np.ndarray:
    """The person's own photo, at its full resolution, warped straight onto
    the result by the canvas placement and then `matrix`. A face the model
    enlarged is drawn from the photo's real detail, not from the smaller copy
    on the canvas. Shrinking is done by area first, which a warp does not."""
    total = _then(matrix, person.photo_matrix())
    rgb = np.asarray(person.image.convert("RGB"))
    factor = float(np.sqrt(abs(np.linalg.det(total[:, :2]))))
    if factor < 1:
        w = max(1, round(rgb.shape[1] * factor))
        h = max(1, round(rgb.shape[0] * factor))
        rgb = cv2.resize(rgb, (w, h), interpolation=cv2.INTER_AREA)
        # A pixel of the smaller copy, back in the photo's own pixels.
        to_photo = np.float64([[person.image.width / w, 0, 0], [0, person.image.height / h, 0]])
        total = _then(total, to_photo)
    bgr = cv2.cvtColor(np.ascontiguousarray(rgb), cv2.COLOR_RGB2BGR)
    return cv2.warpAffine(bgr, total, size, flags=cv2.INTER_LANCZOS4)


def restore(
    scene: np.ndarray,
    result: np.ndarray,
    faces: list[SceneFace],
    people: list[Placement],
) -> Restored:
    """`result` with every protected face of `scene` put back. Both are BGR,
    the same size. Where a face went is found in `scene`; what is pasted is
    the face's own layer among `people` (drawing order), only where it shows.
    A face that cannot be registered is left as the result has it and listed
    in `unrestored`."""
    if scene.shape != result.shape:
        raise ValueError("scene and result must be the same size")
    height, width = scene.shape[:2]
    layers = visible_layers(people)
    by_id = {p.layer_id: p for p in people}
    sift = cv2.SIFT_create(4000)
    result_features = sift.detectAndCompute(cv2.cvtColor(result, cv2.COLOR_BGR2GRAY), None)
    out = result.astype(np.float32)
    registrations = []
    unrestored: list[FaceNotRestored] = []
    for face in faces:
        if not face.protected:
            continue
        try:
            reg = register(scene, result, face, result_features)
        except FaceNotRestored as exc:
            unrestored.append(exc)
            continue
        registrations.append(reg)
        _, shows = layers[face.layer_id]
        original = _warp_photo(by_id[face.layer_id], reg.matrix, (width, height))
        region = _restore_region(face)
        mask = cv2.warpAffine(_ellipse(region, (height, width)), reg.matrix, (width, height))
        feather = max(2.0, 0.08 * region.height * reg.scale)
        mask = cv2.GaussianBlur(mask, (0, 0), feather)
        # The cutout's own edge is the feather where the ellipse goes past it.
        mask = mask * cv2.warpAffine(shows, reg.matrix, (width, height), flags=cv2.INTER_LINEAR)
        original = _match_colour(original, result, mask)
        mask = mask * _pasteable(original, result, face, reg, feather)
        out = out * (1 - mask[..., None]) + original.astype(np.float32) * mask[..., None]
    return Restored(np.clip(out, 0, 255).astype(np.uint8), registrations, unrestored)


# --- Faces that were not there ----------------------------------------------

# A face in the result counts as a person only if the detector is sure and it
# is about as large as the people's faces: the background's illustrated faces
# are mostly smaller, and the ones that are large were already in the scene.
EXTRA_SCORE = 0.8
EXTRA_MIN_RELATIVE_HEIGHT = 0.6  # of the median height of the people's faces
EXPLAINED_IOU = 0.25


@dataclass(frozen=True)
class ExtraFace:
    box: Box
    score: float

    def as_json(self) -> dict:
        return {"box": self.box.as_list(), "score": round(self.score, 2)}


def extra_faces(
    scene: np.ndarray,
    result: np.ndarray,
    faces: list[SceneFace],
    registrations: list[Registration],
    detector: Detector | None = None,
) -> list[ExtraFace]:
    """Faces in the result that are neither a restored face, nor a face of a
    person in the layers (protected or hidden), nor a face the detector also
    finds in the scene, allowing for the model having moved things as much
    as it moved the people."""
    detector = detector or detect
    restored = [r.box_in_result for r in registrations]
    reference = [r.face.box.height * r.scale for r in registrations] or [
        f.box.height for f in faces if f.box.height >= MIN_FACE_HEIGHT
    ]
    if not reference:
        reference = [MIN_FACE_HEIGHT / EXTRA_MIN_RELATIVE_HEIGHT]
    min_height = max(MIN_FACE_HEIGHT, EXTRA_MIN_RELATIVE_HEIGHT * float(np.median(reference)))
    moves = [np.eye(2, 3)] + [r.matrix for r in registrations]
    known = [d.box for d in detector(scene, 0.5)] + [f.box for f in faces]
    candidates = [known_box.transformed(m) for known_box in known for m in moves]
    extra = []
    for detection in detector(result, EXTRA_SCORE):
        box = detection.box
        if box.height < min_height:
            continue
        if any(box.iou(r) >= EXPLAINED_IOU or box.overlap(r) >= 0.5 for r in restored):
            continue
        if any(box.iou(c) >= EXPLAINED_IOU for c in candidates):
            continue
        extra.append(ExtraFace(box, detection.score))
    return extra
