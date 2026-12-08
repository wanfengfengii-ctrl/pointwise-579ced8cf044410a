"""Shared domain logic for the two-beat clip trial (两拍片花试播).

A trial binds a complete two-beat base revision (mixed with the ordinary mute
rules) to one reserved empty track, one reserved source number and a fixed set
of whole-segment candidates.  Every beat mixes the *unclamped* base sum with
the candidate's additive sample and clamps exactly once to ``[-100, 100]``.

The feasibility engine keeps the cross-ledger invariant: after every permit
signing or first take receipt there must remain at least one whole candidate
that simultaneously reproduces every signed permit sample and the received
take (once one exists).
"""

from dataclasses import dataclass

from station.db import Problem, identifier
from station.program.arrangement import active_tracks_at
from station.program.mix import OriginRef, clamp_public_sample, origins_from_dicts
from station.sources.coverage import find_missing_source_beats
from station.sources.readback import read_source_samples

TRIAL_BEAT_COUNT = 2


@dataclass(frozen=True)
class TrialBaseBeat:
    beat: int
    """Actual arrangement beat number."""
    total: int
    """Unclamped sum of all active base component samples at this beat."""
    origins: tuple[OriginRef, ...]
    """Base provenance in arrangement track order (the reserved track is absent)."""


@dataclass(frozen=True)
class TrialRegistration:
    trial_id: str
    run_id: str
    revision_id: str
    track: str
    source_id: str
    first_beat: int
    last_beat: int
    candidates: dict[str, tuple[int, int]]
    base_beats: tuple[TrialBaseBeat, ...]

    def position(self, beat):
        """Return the candidate/base position (0 or 1) for an actual beat."""
        if beat == self.first_beat:
            return 0
        if beat == self.last_beat:
            return 1
        return None

    def mixed_sample(self, beat, candidate_id):
        position = self.position(beat)
        if position is None:
            raise KeyError(beat)
        base_total = self.base_beats[position].total
        return clamp_public_sample(base_total + self.candidates[candidate_id][position])

    def to_dict(self):
        return {
            'trial_id': self.trial_id,
            'run_id': self.run_id,
            'revision_id': self.revision_id,
            'track': self.track,
            'source_id': self.source_id,
            'first_beat': self.first_beat,
            'last_beat': self.last_beat,
            'candidates': {cid: list(values) for cid, values in self.candidates.items()},
            'base_beats': [
                {
                    'beat': base.beat,
                    'total': base.total,
                    'origins': [
                        {'source_id': origin.source_id, 'track': origin.track,
                         'beat': origin.beat, 'offset': origin.offset}
                        for origin in base.origins
                    ],
                }
                for base in self.base_beats
            ],
        }

    @classmethod
    def from_dict(cls, payload):
        candidates = {
            key: (int(values[0]), int(values[1]))
            for key, values in payload['candidates'].items()
        }
        base_beats = tuple(
            TrialBaseBeat(
                beat=item['beat'],
                total=item['total'],
                origins=origins_from_dicts(item['origins']),
            )
            for item in payload['base_beats']
        )
        return cls(
            trial_id=payload['trial_id'],
            run_id=payload['run_id'],
            revision_id=payload['revision_id'],
            track=payload['track'],
            source_id=payload['source_id'],
            first_beat=payload['first_beat'],
            last_beat=payload['last_beat'],
            candidates=candidates,
            base_beats=base_beats,
        )


def parse_candidates(value):
    """Validate the fixed candidate object: non-empty, named by identifiers,
    each value exactly two strict integer samples in base beat order."""
    if not isinstance(value, dict) or not value:
        raise Problem(400, 'candidates_required')
    candidates = {}
    for key, samples in value.items():
        candidate_id = identifier(key, 'candidates')
        if (not isinstance(samples, list) or len(samples) != TRIAL_BEAT_COUNT
                or any(type(sample) is not int for sample in samples)):
            raise Problem(400, 'invalid_candidate_samples', candidate_id=candidate_id)
        candidates[candidate_id] = (samples[0], samples[1])
    return candidates


def build_base_beats(connection, revision):
    """Compute the two unclamped base beats and their origins.

    The base must be complete under the ordinary mute rules; missing coordinates
    raise the same ``missing_required_samples`` conflict as a normal proof.
    """
    active = tuple(
        (beat, active_tracks_at(revision, beat))
        for beat in range(revision.first_beat, revision.last_beat + 1)
    )
    required = tuple((track, beat) for beat, tracks in active for track in tracks)
    recorded = read_source_samples(connection, required)
    missing = find_missing_source_beats(required, recorded)
    if missing:
        raise Problem(409, 'missing_required_samples', missing=missing)
    base_beats = []
    for beat, tracks in active:
        total = 0
        origins = []
        for track in tracks:
            item = recorded[track, beat]
            total += item.sample
            origins.append(OriginRef(item.source_id, item.track, item.beat, item.offset))
        base_beats.append(TrialBaseBeat(beat, total, tuple(origins)))
    return tuple(base_beats)


def candidate_matches_permit(registration, candidate_id, beat, permit_sample):
    position = registration.position(beat)
    if position is None or candidate_id not in registration.candidates:
        return False
    base_total = registration.base_beats[position].total
    candidate_sample = registration.candidates[candidate_id][position]
    return clamp_public_sample(base_total + candidate_sample) == permit_sample


def feasible_candidates(registration, permits, received_candidate_id=None):
    """Return the candidate ids that realize every signed permit sample and,
    once a take has been received, equal the received whole candidate.

    ``permits`` maps actual beat numbers to the signed (post-clamp) samples.
    The result is ordered by candidate registration order.
    """
    feasible = []
    for candidate_id in registration.candidates:
        if received_candidate_id is not None and candidate_id != received_candidate_id:
            continue
        if all(
            candidate_matches_permit(registration, candidate_id, beat, sample)
            for beat, sample in permits.items()
        ):
            feasible.append(candidate_id)
    return tuple(feasible)
