# 0016 — A face that cannot be restored warns too; bystanders are not protected

**Status:** Accepted · 2026-12-07

## Context

ADR 0015 made the checks warn instead of discarding the picture, but kept
one outright failure after the engine: a protected face that cannot be
registered and put back. The host then saw «No se pudo mejorar» and never
the picture.

In practice the face that failed was often not anyone in the episode. A
guest's news photo had a passer-by cut by its left edge and another person
far behind the guest. Every face in a person layer was protected, and the
prompt told the engine that the photo "shows four people. Every person in it
must be in the result". The engine did as asked: it turned the passer-by into
a whole new person, whose face could not be matched to the sliver in the
photo. Four runs in a row failed this way, and every one was paid for.

Choices that could have gone the other way:

- Keep failing outright on an unrestored face, or show the picture with a
  warning.
- Paste nothing for an unrestored face, or stop at the first one.
- Leave every detected face protected, or tell bystanders apart, and how.

## Decision

- **An unrestored face warns, it does not discard.** Every face that can be
  registered is put back; one that cannot is left as the engine drew it.
  The run ends `ready` with its picture and the warning «No se pudo devolver
  la cara original del conductor / de un invitado: la que se ve la dibujó la
  IA», one per person, alongside any other check's warning. As with any
  warning (ADR 0015), the picture is hers only once she taps «Usar esta».
- **A bystander is not protected.** A face is a bystander when it is cut by
  the edge of its photo or of the canvas *and* shorter than three quarters
  of the largest face in the same layer. A whole face, however small, and
  the main face of a layer, even cut by the canvas, stay protected.
- **The engine is told only about the people who count.** The number of
  people given for each reference photo counts protected faces only, so
  neither bystanders nor faces hidden under another layer are asked for.

## Consequences

- No paid-for picture is lost to a face the host may not care about; a
  picture with a face the model drew can now reach the phone if she does
  not read the warning. The faces she does care about are hers and the
  guests' she put there, and she is the one who knows them (ADR 0004).
- Part of ADR 0015 no longer holds: what still fails outright is only
  anything before the faces are restored.
- A person far behind the guest, whole in the photo, is still protected and
  can still produce the warning.

## What would reverse it

The host using pictures with a drawn face she later regrets, or a better
way to tell the people in the episode from the people around them.
