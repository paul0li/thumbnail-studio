"""Faces from the layers, registration and the added-face check, on
synthetic pictures (there are no real faces in the repository)."""

import cv2
import numpy as np
import pytest
from PIL import Image

from studio import faces

from .conftest import texture


def placement(image, x=640, y=360, scale=1.0, flip=False, layer_id="p"):
    return faces.Placement(layer_id, image, x, y, scale, image.width, image.height, flip)


def test_a_point_in_the_photo_lands_where_the_canvas_draws_it():
    photo = Image.new("RGBA", (200, 100))
    p = placement(photo, x=500, y=300, scale=2.0)
    assert p.to_canvas(0, 0) == (300, 200)
    assert p.to_canvas(200, 100) == (700, 400)
    mirrored = placement(photo, x=500, y=300, scale=2.0, flip=True)
    assert mirrored.to_canvas(0, 0) == (700, 200)
    box = mirrored.box_to_canvas(faces.Box(0, 0, 50, 50))
    assert box.as_list() == [600, 200, 700, 300]


def test_the_photo_may_be_drawn_at_another_size_than_its_file():
    photo = Image.new("RGBA", (400, 200))
    p = faces.Placement("p", photo, 640, 360, 1.0, 200, 100, False)
    assert p.to_canvas(400, 200) == (740, 410)


def test_a_face_under_a_later_layer_is_not_protected():
    under = Image.new("RGBA", (200, 200), (200, 100, 100, 255))
    cover = Image.new("RGBA", (200, 200), (10, 10, 10, 255))

    def detector(bgr, score):
        return [faces.Detection(faces.Box(50, 50, 150, 150), 0.9)]

    found = faces.faces_in_layers(
        [placement(under, layer_id="under"), placement(cover, x=660, layer_id="cover")],
        detector,
    )
    by_layer = {f.layer_id: f for f in found}
    assert by_layer["under"].visible < 0.2
    assert not by_layer["under"].protected
    assert by_layer["cover"].visible == pytest.approx(1.0)
    assert by_layer["cover"].protected


def test_a_face_off_the_canvas_is_not_protected():
    photo = Image.new("RGBA", (200, 200), (200, 100, 100, 255))
    found = faces.faces_in_layers(
        [placement(photo, x=1330)],
        lambda bgr, s: [faces.Detection(faces.Box(50, 50, 150, 150), 0.9)],
    )
    assert found[0].visible < faces.MIN_VISIBLE


def test_a_small_face_cut_by_the_edge_is_a_bystander_and_not_protected():
    photo = Image.new("RGBA", (400, 300), (200, 100, 100, 255))

    def detector(bgr, score):
        return [
            faces.Detection(faces.Box(150, 60, 250, 180), 0.95),  # the guest
            faces.Detection(faces.Box(-10, 100, 50, 180), 0.9),  # a passer-by, cut
            faces.Detection(faces.Box(300, 100, 360, 180), 0.9),  # small, but whole
        ]

    guest, passer_by, behind = faces.faces_in_layers([placement(photo)], detector)
    assert guest.protected and not guest.bystander
    assert passer_by.bystander and not passer_by.protected
    assert behind.protected and not behind.bystander


def test_a_main_face_cut_by_the_canvas_edge_is_still_protected():
    photo = Image.new("RGBA", (200, 200), (200, 100, 100, 255))
    found = faces.faces_in_layers(
        [placement(photo, x=1240)],
        lambda bgr, s: [faces.Detection(faces.Box(50, 50, 150, 150), 0.9)],
    )
    assert not found[0].bystander
    assert found[0].protected


def bgr(image):
    return cv2.cvtColor(np.asarray(image.convert("RGB")), cv2.COLOR_RGB2BGR)


def shifted(image, dx, dy, scale):
    matrix = np.float32([[scale, 0, dx], [0, scale, dy]])
    return cv2.warpAffine(bgr(image), matrix, image.size, borderMode=cv2.BORDER_REFLECT)


FACE = faces.SceneFace("p", faces.Box(500, 250, 640, 420), 1.0)


def whole(scene):
    """The scene as one person layer covering the canvas."""
    return [placement(scene)]


def test_registration_finds_how_the_engine_moved_and_scaled_a_face():
    scene = texture((1280, 720), seed=5)
    result = shifted(scene, 40, -20, 1.08)
    reg = faces.register(bgr(scene), result, FACE)
    assert reg.scale == pytest.approx(1.08, abs=0.01)
    moved = reg.box_in_result
    assert moved.x0 == pytest.approx(500 * 1.08 + 40, abs=2)
    assert moved.y0 == pytest.approx(250 * 1.08 - 20, abs=2)


def test_a_face_that_is_not_in_the_result_is_left_as_drawn_and_reported():
    scene = texture((1280, 720), seed=5)
    other = bgr(texture((1280, 720), seed=6))
    with pytest.raises(faces.FaceNotRestored):
        faces.register(bgr(scene), other, FACE)
    restored = faces.restore(bgr(scene), other, [FACE], whole(scene))
    assert restored.registrations == []
    assert [exc.face for exc in restored.unrestored] == [FACE]
    assert np.array_equal(restored.image, other)


def test_restoring_puts_the_original_face_back_where_it_went():
    scene = texture((1280, 720), seed=5)
    result = shifted(scene, 40, -20, 1.08)
    # The engine smeared the face: blur it where it went.
    region = (slice(250, 450), slice(560, 720))
    result[region] = cv2.GaussianBlur(result[region], (0, 0), 6)
    expected = shifted(scene, 40, -20, 1.08)
    restored = faces.restore(bgr(scene), result, [FACE], whole(scene))
    inner = (slice(300, 400), slice(600, 680))
    sharpness = [cv2.Laplacian(img[inner], cv2.CV_64F).var() for img in (result, restored.image)]
    # The detail is back (its colour is matched to the blurred light, so the
    # pixels are not the original's exactly).
    assert sharpness[1] > 5 * sharpness[0]
    before = np.abs(result[inner].astype(float) - expected[inner]).mean()
    after = np.abs(restored.image[inner].astype(float) - expected[inner]).mean()
    assert after < before * 0.75
    # Far from the face, the result is untouched.
    far = (slice(600, 700), slice(50, 200))
    assert np.array_equal(restored.image[far], result[far])


def test_what_sits_over_the_head_in_the_scene_is_not_pasted_back():
    # The person's layer stops above the head; the scene has the plain title
    # there, which the engine moved away.
    person = texture((1280, 720), seed=5).convert("RGBA")
    person.paste((0, 0, 0, 0), (0, 0, 1280, 230))
    background = texture((1280, 720), seed=7)
    clean = background.copy()
    clean.paste(person, (0, 0), person)
    scene = clean.copy()
    scene.paste((255, 255, 255), (520, 180, 620, 225))
    result = shifted(clean, 40, -20, 1.08)
    restored = faces.restore(bgr(scene), result, [FACE], [placement(person)])
    assert restored.registrations
    # Where the old title would land, the result is untouched.
    above = (slice(180, 220), slice(600, 690))
    assert np.array_equal(restored.image[above], result[above])


def test_text_the_engine_drew_over_the_hair_stays_in_front():
    scene = texture((1280, 720), seed=5)
    result = shifted(scene, 40, -20, 1.08)
    # The face went to about (580, 250)-(731, 433). The engine smeared it and
    # drew a yellow word with a dark outline over the hair, above the brows.
    face = (slice(250, 450), slice(560, 720))
    result[face] = cv2.GaussianBlur(result[face], (0, 0), 6)
    word = (slice(160, 205), slice(540, 770))
    result[word] = (20, 20, 20)
    result[165:200, 545:765] = (0, 210, 250)
    restored = faces.restore(bgr(scene), result, [FACE], whole(scene))
    assert restored.registrations
    # The word and its outline are left as the engine drew them (to within the
    # last trace of the feather)...
    assert np.abs(restored.image[word].astype(int) - result[word]).max() <= 3
    # ...and the face's detail is back all the same.
    inner = (slice(300, 400), slice(600, 680))
    sharpness = [cv2.Laplacian(img[inner], cv2.CV_64F).var() for img in (result, restored.image)]
    assert sharpness[1] > 5 * sharpness[0]


def test_a_face_the_engine_enlarged_is_restored_from_the_full_photo():
    # The photo is three times the size it is drawn at; the engine doubled
    # the person. Pasting from the canvas copy would be blurred.
    photo = texture((960, 960), seed=5)
    person = placement(photo, scale=1 / 3)
    scene = Image.new("RGB", (1280, 720), (90, 90, 90))
    canvas, alpha = person.on_canvas()
    scene = cv2.cvtColor(canvas, cv2.COLOR_BGR2RGB) * alpha[..., None] + np.asarray(scene) * (
        1 - alpha[..., None]
    )
    scene = Image.fromarray(scene.astype(np.uint8))
    face = faces.SceneFace("p", faces.Box(580, 300, 700, 420), 1.0)
    result = shifted(scene, -640, -360, 2.0)
    restored = faces.restore(bgr(scene), result, [face], [person])
    (reg,) = restored.registrations
    assert reg.scale == pytest.approx(2.0, abs=0.02)
    inner = (slice(300, 420), slice(580, 700))
    # What the full photo looks like drawn at that size, for reference.
    sharp = cv2.resize(bgr(photo), (640, 640), interpolation=cv2.INTER_AREA)[140:260, 260:380]
    detail = [
        cv2.Laplacian(img, cv2.CV_64F).var()
        for img in (result[inner], restored.image[inner], sharp)
    ]
    assert detail[1] > 3 * detail[0]
    assert detail[1] > 0.5 * detail[2]


def test_hidden_faces_are_not_registered():
    scene = texture((1280, 720), seed=5)
    other = bgr(texture((1280, 720), seed=6))
    hidden = faces.SceneFace("p", FACE.box, 0.2)
    assert faces.restore(bgr(scene), other, [hidden], whole(scene)).registrations == []


def test_a_large_new_face_is_extra_and_a_known_or_small_one_is_not():
    scene = bgr(texture((1280, 720), seed=5))
    result = shifted(texture((1280, 720), seed=5), 40, -20, 1.08)
    reg = faces.register(scene, result, FACE)
    in_scene = faces.Detection(faces.Box(100, 100, 220, 260), 0.9)
    seen = {"scene": [in_scene], "result": []}

    def detector(image, score):
        which = "scene" if image is scene else "result"
        return [d for d in seen[which] if d.score >= score]

    seen["result"] = [
        # The restored face, where it went.
        faces.Detection(reg.box_in_result, 0.95),
        # The background face that was already in the scene, moved like the people.
        faces.Detection(in_scene.box.transformed(reg.matrix), 0.9),
        # A small illustrated face.
        faces.Detection(faces.Box(900, 100, 950, 160), 0.95),
    ]
    assert faces.extra_faces(scene, result, [FACE], [reg], detector) == []
    new = faces.Detection(faces.Box(900, 300, 1040, 480), 0.92)
    seen["result"].append(new)
    (extra,) = faces.extra_faces(scene, result, [FACE], [reg], detector)
    assert extra.box == new.box
