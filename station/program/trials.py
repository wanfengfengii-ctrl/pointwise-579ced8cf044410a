"""Orchestration-side trial registry and late take receipts.

The program ledger owns the fixed trial registration, the reserved track and
source number, the received whole-segment take and a mirror of the permits
signed by the public (air) service.  The mirror is written by the air service
through an internal idempotent endpoint; it lets ``/trial-takes`` enforce the
shared candidate feasibility invariant using only the program ledger.
"""

import json

from station.db import Problem, beat_number, encode, identifier, transaction
from station.program.arrangement import read_revision
from station.sources.ingest import AudioBlock, ingest
from station.sources.tracks import get_track
from station.trial import (
    TRIAL_BEAT_COUNT,
    TrialRegistration,
    build_base_beats,
    feasible_candidates,
    parse_candidates,
)


def init_trials(connection):
    connection.execute('''
        CREATE TABLE IF NOT EXISTS trials (
            trial_id TEXT PRIMARY KEY NOT NULL,
            run_id TEXT NOT NULL UNIQUE,
            track TEXT NOT NULL UNIQUE,
            source_id TEXT NOT NULL UNIQUE,
            revision_id TEXT NOT NULL,
            first_beat INTEGER NOT NULL,
            last_beat INTEGER NOT NULL,
            payload TEXT NOT NULL
        )
    ''')
    connection.execute('''
        CREATE TABLE IF NOT EXISTS trial_takes (
            trial_id TEXT PRIMARY KEY NOT NULL REFERENCES trials(trial_id),
            candidate_id TEXT NOT NULL,
            samples TEXT NOT NULL
        )
    ''')
    connection.execute('''
        CREATE TABLE IF NOT EXISTS trial_permit_mirrors (
            request_id TEXT PRIMARY KEY NOT NULL,
            permit_id TEXT NOT NULL UNIQUE,
            trial_id TEXT NOT NULL,
            run_id TEXT NOT NULL,
            beat INTEGER NOT NULL,
            sample INTEGER NOT NULL,
            origins TEXT NOT NULL,
            UNIQUE (trial_id, beat)
        )
    ''')


def _summary(registration):
    return {
        'trial_id': registration.trial_id,
        'run_id': registration.run_id,
        'first_beat': registration.first_beat,
        'last_beat': registration.last_beat,
    }


def _prepare_registration(connection, body):
    trial_id = identifier(body.get('trial_id'), 'trial_id')
    run_id = identifier(body.get('run_id'), 'run_id')
    revision_id = identifier(body.get('revision_id'), 'revision_id')
    track = identifier(body.get('track'), 'track')
    source_id = identifier(body.get('source_id'), 'source_id')
    candidates = parse_candidates(body.get('candidates'))
    revision = read_revision(connection, revision_id)
    if revision.last_beat - revision.first_beat != TRIAL_BEAT_COUNT - 1:
        raise Problem(409, 'trial_revision_not_two_beats', revision_id=revision_id,
                      first_beat=revision.first_beat, last_beat=revision.last_beat)
    base_beats = build_base_beats(connection, revision)
    registration = TrialRegistration(
        trial_id=trial_id,
        run_id=run_id,
        revision_id=revision_id,
        track=track,
        source_id=source_id,
        first_beat=revision.first_beat,
        last_beat=revision.last_beat,
        candidates=candidates,
        base_beats=base_beats,
    )
    return registration, revision


def register_trial(connection, body):
    registration, revision = _prepare_registration(connection, body)
    payload = encode(registration.to_dict())
    with transaction(connection):
        existing = connection.execute(
            'SELECT payload FROM trials WHERE trial_id = ?', (registration.trial_id,)
        ).fetchone()
        if existing is not None:
            if existing['payload'] != payload:
                raise Problem(409, 'trial_registration_conflict',
                               trial_id=registration.trial_id)
            return _summary(registration)
        # The dedicated track must be an opened, still-empty track outside the
        # base arrangement track order.
        get_track(connection, registration.track)
        if registration.track in revision.tracks:
            raise Problem(409, 'trial_track_in_base_arrangement',
                          track=registration.track)
        occupied = connection.execute(
            'SELECT 1 FROM source_samples WHERE track = ? LIMIT 1',
            (registration.track,),
        ).fetchone()
        if occupied is not None:
            raise Problem(409, 'trial_reserved_track_not_empty', track=registration.track)
        source_used = connection.execute(
            'SELECT 1 FROM source_blocks WHERE source_id = ?',
            (registration.source_id,),
        ).fetchone()
        if source_used is not None:
            raise Problem(409, 'trial_reserved_source_used', source_id=registration.source_id)
        clash = connection.execute(
            'SELECT trial_id FROM trials WHERE run_id = ? OR track = ? OR source_id = ? LIMIT 1',
            (registration.run_id, registration.track, registration.source_id),
        ).fetchone()
        if clash is not None:
            raise Problem(409, 'trial_registration_resource_conflict',
                          trial_id=clash['trial_id'])
        connection.execute('''
            INSERT INTO trials
                (trial_id, run_id, track, source_id, revision_id, first_beat, last_beat, payload)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        ''', (registration.trial_id, registration.run_id, registration.track,
              registration.source_id, registration.revision_id, registration.first_beat,
              registration.last_beat, payload))
    return _summary(registration)


def read_trial_registration(connection, trial_id):
    row = connection.execute('SELECT payload FROM trials WHERE trial_id = ?',
                            (trial_id,)).fetchone()
    if row is None:
        raise Problem(404, 'unknown_trial', trial_id=trial_id)
    return TrialRegistration.from_dict(json.loads(row['payload']))


def read_trial_view(connection, trial_id):
    registration = read_trial_registration(connection, trial_id)
    take = connection.execute(
        'SELECT candidate_id, samples FROM trial_takes WHERE trial_id = ?',
        (trial_id,),
    ).fetchone()
    received_take = None
    if take is not None:
        received_take = {
            'candidate_id': take['candidate_id'],
            'samples': json.loads(take['samples']),
        }
    view = registration.to_dict()
    view['received_take'] = received_take
    return view


def mirror_trial_permit(connection, trial_id, body):
    """Idempotent internal mirror of a permit signed by the air service."""
    registration = read_trial_registration(connection, trial_id)
    request_id = identifier(body.get('request_id'), 'request_id')
    permit_id = identifier(body.get('permit_id'), 'permit_id')
    beat = beat_number(body.get('beat'))
    sample = body.get('sample')
    if type(sample) is not int:
        raise Problem(400, 'invalid_sample', field='sample')
    origins = body.get('origins')
    if not isinstance(origins, list):
        raise Problem(400, 'invalid_origins')
    if body.get('trial_id') != trial_id or body.get('run_id') != registration.run_id:
        raise Problem(409, 'trial_permit_mirror_binding_conflict', request_id=request_id)
    origins_payload = encode(origins)
    with transaction(connection):
        previous = connection.execute(
            'SELECT permit_id, trial_id, run_id, beat, sample, origins '
            'FROM trial_permit_mirrors WHERE request_id = ?',
            (request_id,),
        ).fetchone()
        if previous is not None:
            same = (
                previous['permit_id'] == permit_id
                and previous['trial_id'] == trial_id
                and previous['run_id'] == registration.run_id
                and previous['beat'] == beat
                and previous['sample'] == sample
                and previous['origins'] == origins_payload
            )
            if not same:
                raise Problem(409, 'trial_permit_mirror_conflict', request_id=request_id)
            return {'request_id': request_id, 'mirrored': True}
        connection.execute('''
            INSERT INTO trial_permit_mirrors
                (request_id, permit_id, trial_id, run_id, beat, sample, origins)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        ''', (request_id, permit_id, trial_id, registration.run_id, beat, sample,
              origins_payload))
    return {'request_id': request_id, 'mirrored': True}


def _mirrored_permits(connection, trial_id):
    rows = connection.execute(
        'SELECT beat, sample FROM trial_permit_mirrors WHERE trial_id = ?',
        (trial_id,),
    )
    return {row['beat']: row['sample'] for row in rows}


def _take_response(registration, candidate_id, block, receipt):
    return {
        'trial_id': registration.trial_id,
        'candidate_id': candidate_id,
        'block': block,
        'receipt': receipt,
    }


def receive_trial_take(connection, body):
    trial_id = identifier(body.get('trial_id'), 'trial_id')
    candidate_id = identifier(body.get('candidate_id'), 'candidate_id')
    samples = body.get('samples')
    if (not isinstance(samples, list)
            or len(samples) != TRIAL_BEAT_COUNT
            or any(type(sample) is not int for sample in samples)):
        raise Problem(400, 'invalid_trial_take_samples')
    registration = read_trial_registration(connection, trial_id)

    existing = connection.execute(
        'SELECT candidate_id, samples FROM trial_takes WHERE trial_id = ?',
        (trial_id,),
    ).fetchone()
    if existing is not None:
        stored_samples = tuple(json.loads(existing['samples']))
        if (existing['candidate_id'] != candidate_id
                or stored_samples != tuple(samples)):
            raise Problem(409, 'trial_take_request_conflict', trial_id=trial_id)
        block = AudioBlock(registration.source_id, registration.track,
                           registration.first_beat, stored_samples)
        receipt = ingest(connection, block)
        return _take_response(registration, candidate_id, block, receipt)

    if candidate_id not in registration.candidates:
        raise Problem(404, 'unknown_trial_candidate', candidate_id=candidate_id)
    if tuple(samples) != registration.candidates[candidate_id]:
        raise Problem(409, 'trial_take_candidate_mismatch',
                      trial_id=trial_id, candidate_id=candidate_id)

    # The signed permits constrain receipt from their issuance moment, even
    # before any permit is loaded or played.  The chosen whole candidate must
    # satisfy every signed sample together with the base mix.
    permits = _mirrored_permits(connection, trial_id)
    feasible = feasible_candidates(registration, permits,
                                  received_candidate_id=candidate_id)
    if not feasible:
        raise Problem(409, 'trial_constraint_conflict', trial_id=trial_id,
                      candidate_id=candidate_id,
                      signed_permits=[{'beat': beat, 'sample': sample}
                                      for beat, sample in sorted(permits.items())])

    block = AudioBlock(registration.source_id, registration.track,
                        registration.first_beat, tuple(samples))
    receipt = ingest(connection, block)
    with transaction(connection):
        connection.execute('''
            INSERT INTO trial_takes (trial_id, candidate_id, samples)
            VALUES (?, ?, ?)
            ON CONFLICT (trial_id) DO NOTHING
        ''', (trial_id, candidate_id, encode(list(samples))))
    return _take_response(registration, candidate_id, block, receipt)


def assert_trial_resource_not_reserved(connection, track, source_id):
    """Ordinary source ingestion may never use a trial's reserved track or
    reserved source number; those are only reachable through /trial-takes."""
    row = connection.execute(
        'SELECT trial_id FROM trials WHERE track = ? OR source_id = ? LIMIT 1',
        (track, source_id),
    ).fetchone()
    if row is not None:
        raise Problem(409, 'reserved_trial_resource', trial_id=row['trial_id'])
