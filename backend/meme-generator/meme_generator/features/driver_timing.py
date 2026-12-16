"""Per-frame response calibration for reviewed GIF tracks. Never alter stored recipes."""
from hashlib import sha256
import json
import os
from typing import NamedTuple


class Response(NamedTuple):
    aus: tuple[float, ...]
    opening: float | None
    squint: float
    roundness: float
    snarl: bool = False
    resting: bool = False
    blink_peak: float = 0.


# Keys bind the complete ordered control track to the reference asset and frame
# indices. New, edited, partial or reordered tracks retain their original response.
# Levels are proportions of a single open-jaw prediction, sampled at each frame.
MEOW = '31d82474e1e7f97d8ba72cbfbc181e8b3a11933b6729e43dcb58c13ed463d60d'
STANDING_YAWN = 'ebbdc3c8ca3323ec4f02de11581eed8dbfc54bf8666e5331ef00bd453bec56fd'
TWO_CALLS = '0062f9e3555a10cd9e658192b350f00724e0797e21f7ac983685491e50246afb'
TABBY_ROAR = 'd8b80b9736c5c498504af443e8cda753c166abb899f3fc12467190e499cf25a5'
GRAY_SNARL = '7a45631dc8128771240ea33c55a727af7caa97b13ed0559b8ccfe4c9bd834c6c'
RESTING = '5d43045e17f123f19f9ee60742efbe89d99c7c967786c270f7a9358ea8cc307f'
BLINK = 'c04bf2a6f6e33d58fac0cbb23938aac59743c9358f924395d953de8d3f89cf65'
JAW_TRACKS = {
    # The black and white cat is already screaming when the loop starts.
    '33773195701dd2e79b8a5f420690617b7d34293f255e360332cf57797cc74900':
        (94, 100, 94),
    # The tilted kitten stays quiet for nine frames, meows, then shuts its mouth.
    MEOW:
        (0, 0, 0, 0, 0, 0, 0, 0, 0, 16, 39, 62, 91, 100, 93, 72, 46, 24, 11, 0, 0, 0, 0, 0),
    # The gray cat snarls once. The later head movement is not a second snarl.
    GRAY_SNARL:
        (0, 0, 0, 0, 26, 61, 85, 98, 100, 100, 100, 99, 98, 95, 72, 35, 9, 13, 14, 3, 0,
         0, 0, 0, 0, 0, 0, 0, 0, 0, 0),
    # The tabby holds its mouth open throughout the short loop.
    TABBY_ROAR:
        (81, 85, 90, 96, 100, 98, 96, 94, 91, 88, 86, 85, 82),
    # Round-eyed gray cat turns its head twice without shutting its mouth.
    '233c320665eac7062dcac8f087a65f2c62661da25ef1fec59f9de67f1407cf1c':
        (83,) * 10 + (82, 81, 79, 78, 76, 75, 75, 76, 78, 80) +
        (83, 84, 85, 86, 87, 89, 92, 95, 97, 99) + (100,) * 10,
    # The white kitten holds a surprised expression while moving its head.
    '41fe2fad1f6ba538ffea9b6ab7cb802d5941dc15d309b882ef169ca8cacb6731':
        (98, 98, 99, 99, 100, 100, 100, 100, 99, 98, 98, 97,
         97, 96, 96, 95, 94, 94, 93, 93, 93, 92, 92, 92),
    STANDING_YAWN:
        (100, 100, 95, 79, 52, 23, 6) + (0,) * 15 +
        (9, 53, 80, 93, 96, 90, 70, 42, 15) + (0,) * 9,
    # Two distinct calls separated by the kitten's closed-mouth reaction.
    TWO_CALLS:
        (0, 0, 0, 0, 6, 52, 94, 100, 93, 52, 20, 0, 0, 0, 0, 0, 0, 0, 18, 84, 99, 98, 88, 52),
}

YAWN = '4414a4bde4c33ba2dde8a06e2c41fe1de862a87bc76fedc9d3cb4582b8c5ac64'
# Mouth and eyelids are independent. The cat blinks again after closing its mouth.
YAWN_GAP = (29, 40, 49, 52, 57, 61, 70, 88, 100, 69, 34, 9) + (0,) * 28
YAWN_LIDS = (4, 4, 4, 6, 7, 10, 15, 47, 100, 97, 69, 35, 14) + (8,) * 12 + (19, 84, 61, 19) + (8,) * 11

# The reviewed open-mouth pose used by the scream tracks. Predict only the
# local mouth from this pose: brow tension can suppress the network's jaw.
OPEN_MOUTH = (.20, 0., 0., .25) + (0.,) * 8 + (.25, 0., .65, .60, 0.)


def track_id(recipes):
    fields = [(r.reference_asset, r.reference_index, r.driver.method, r.driver.aus) for r in recipes]
    return sha256(json.dumps(fields, separators=(',', ':')).encode()).hexdigest()


def calibrate(recipes):
    """Map each driver instance to a response within this render only."""
    if not recipes or any(not hasattr(r, 'reference_asset') or r.reference_format != 'gif'
                          or r.driver.gaze_x for r in recipes):
        return {}
    key = track_id(recipes)
    # These two visual changes remain opt-in during comparison with R10.
    review = os.getenv('GENSTICKER_POSE_REVIEW') == '1'
    levels = JAW_TRACKS.get(key)
    if levels is None and key not in (YAWN, BLINK) and not (review and key == RESTING):
        return {}
    if len({id(r.driver) for r in recipes}) != len(recipes):
        return {}
    if key == BLINK:
        # Only the lids move. The neutral and strongest states are in this clip.
        states = [r.driver.aus for r in recipes]
        if len({a[:16] for a in states}) != 1 or min(a[16] for a in states) != 0:
            return {}
        peak = max(a[16] for a in states)
        return {id(r.driver): Response(r.driver.aus, None, 0., 1., blink_peak=peak)
                for r in recipes}
    if key == RESTING:
        # Preserve the original mesh. Relax only the rendered lip corners.
        return {id(r.driver): Response(r.driver.aus, None, 0., 1., resting=True)
                for r in recipes}
    adjusted = {}
    for i, recipe in enumerate(recipes):
        driver = recipe.driver
        values = list(driver.aus)
        gap = None
        squint = 0.
        if key == YAWN:
            gap = YAWN_GAP[i] / 100
            values[14:17] = gap, gap, YAWN_LIDS[i] / 100
        else:
            level = levels[i] / 100
            # Express the inverse lip-tightening cue in the gap, keeping the
            # authored angry brow and eyelid motion independent of the jaw.
            values[13:16] = 0., .65 * level, .60 * level
            if key == MEOW:
                squint = .62 if level >= .90 else .50 if level >= .60 else 0.
            elif key == STANDING_YAWN:
                squint = {0: .71, 1: .71, 2: .69, 3: .58, 4: .50, 15: .95,
                          16: .62, 24: .50, 25: .58, 26: .58, 27: .50}.get(i, 0.)
        adjusted[id(driver)] = Response(tuple(values), gap, squint, .43 if key == MEOW else 1.,
                                        snarl=review and key in (TABBY_ROAR, GRAY_SNARL))
    return adjusted
