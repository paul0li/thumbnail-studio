# 0017 — A photo left outside the frame is flagged, removable from the canvas, and not sent as a reference; her own picture is always one tap away

**Status:** Accepted · 2026-12-07 · In part superseded by 0018 (references are sent for every person)

## Context

Taking a person off the thumbnail was only possible from «Edición avanzada».
On a phone, the quick way to get rid of a photo was to drag it into a corner
and shrink it, behind the logo. It no longer showed, but it was still a
person layer: «Mejorar» sent its photo as a reference and told the engine
that everyone in it must be in the result. The engine drew that person a
second time, three runs in a row.

Choices that could have gone the other way:

- Warn with the image model's eyes, or with plain geometry.
- Put «Quitar» on the layer itself, next to its handles, or in one fixed
  place over the canvas.
- Offer her own picture only on the done screen, or also right before and
  right after «Mejorar».
- Keep sending every person layer to the engine, or only those whose face
  shows.

## Decision

- **A photo mostly outside the frame is flagged, by code.** A person or logo
  with less than half of its photo's rectangle on the canvas gets a note
  under the canvas: «… está casi fuera del cuadro: no se ve, pero igual se le
  manda a la IA», with a button to take it off.
- **A round «×» sits on the selected layer's top-left corner**, as in other
  editors, whenever a person, the logo or the subtitle is selected; that
  corner has no resize handle. When the layer is mostly off the canvas, the
  «×» stays at the canvas's edge, where a finger can reach it. «Deshacer»
  brings the layer back, as with any edit.
- **Her own thumbnail can be downloaded without the AI from both ends of
  «Mejorar»**: «Descargar» in the bottom bar next to «Mejorar», once
  everything «Mejorar» needs is there, and «Descargar original» under an improved
  result that is no good.
- **A person whose face does not count is not sent as a reference.** If none
  of a person layer's faces is protected (hidden under another layer, off
  the canvas, or a bystander, ADR 0016), its photo is not sent and the engine
  is not told to keep anyone from it. The layer is still in the scene.

## Consequences

- A forgotten photo is visible as a note before «Mejorar», and costs one tap
  to remove.
- A person photographed from behind, with no face the detector finds, is no
  longer sent as a reference either; the scene still shows them.

## What would reverse it

The note showing for photos the host means to crop at the edge, or the
engine losing people because their photo was not sent.
