# 0018 — Every person layer is sent as a reference, whether or not its face shows

**Status:** Accepted · 2026-12-08

## Context

ADR 0017 stopped sending a person's photo as a reference to the engine when
none of its faces counted (hidden under another layer, off the canvas, or a
bystander). It was written after a photo dragged into a corner to hide it
made the engine draw that guest twice.

That rule answers a slip in the editor with a rule in the improvement, and
it reaches further than the slip: a person seen from behind, or with a face
the detector misses, would also lose their reference. ADR 0017 already
gives the host what fixes the slip itself: a note for a photo mostly outside
the frame, and a «×» on any selected layer.

## Decision

- **Every person layer is sent as a reference**, as before ADR 0017. The
  number of people given for each photo still counts only the faces that
  count (ADR 0016), and is at least one.
- **A photo left outside the frame is the host's to remove**, with the note
  and the «×» of ADR 0017.

## Consequences

- A photo hidden in a corner and left there can still make the engine draw
  that person again; the note under the canvas says so before «Mejorar».
- A person whose face does not show keeps their reference.

## What would reverse it

Hidden photos reaching «Mejorar» often despite the note.
