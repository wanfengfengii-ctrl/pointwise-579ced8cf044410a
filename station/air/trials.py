"""Public (air) service side of the two-beat clip trial.

The air ledger owns the loaded trial field (a ``trial_runs`` row backed by the
same ``air_runs``/position/receipt machinery as ordinary runs), the signed
permits and the per-beat permit loading slots.  Permit signing validates the
requested intended sample against the fixed candidates and the shared
feasibility invariant (including a take already received in the program
ledger), then mirrors the permit back to the program ledger so late takes are
constrained from signing time.
"""

import json
import uuid

from dataclasses import dataclass

from station.air.position import advance_air_position, require_next_air_beat, start_air_position
from station.air.receipts import AirReceipt, record_air_receipt
from station.db import Problem, beat_number, encode, identifier, transaction
from station.program.mix import OriginRef, origins_from_dicts
from station.trial import TrialRegistration, feasible_candidates


@dataclass(frozen=True)
class TrialRun:
    run_id: str
    trial_id: str
    registration: TrialRegistration


@dataclass(frozen=True)
class TrialPermit:
    permit_id: str
    trial_id: str
    run_id: str
    beat: int
    sample: int
    request_id: str
    origins: tuple[OriginRef, ...]


def init_air_trials(connection):
    connection.execute('''
        CREATE TABLE IF NOT EXISTS trial_runs (
            run_id TEXT PRIMARY KEY NOT NULL,
            trial_id TEXT NOT NULL UNIQUE,
            payload TEXT NOT NULL
        )
    ''')
    connection.execute('''
        CREATE TABLE IF NOT EXISTS trial_permits (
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
    connection.execute('''
        CREATE TABLE IF NOT EXISTS trial_permit_loads (
            run_id TEXT NOT NULL,
            beat INTEGER NOT NULL,
            request_id TEXT NOT NULL,
            PRIMARY KEY (run_id, beat)
        )
    ''')
    # Schema migration for air ledgers created before the trial feature.
    columns = {row['name'] for row in connection.execute('PRAGMA table_info(air_receipts)')}
    if 'trial_id' not in columns:
        connection.execute('ALTER TABLE air_receipts ADD COLUMN trial_id TEXT')
    if 'permit_id' not in columns:
        connection.execute('ALTER TABLE air_receipts ADD COLUMN permit_id TEXT')


def find_trial_run(connection, run_id):
    row = connection.execute(
        'SELECT trial_id, payload FROM trial_runs WHERE run_id = ?', (run_id,)
    ).fetchone()
    if row is None:
        return None
    return TrialRun(run_id, row['trial_id'], TrialRegistration.from_dict(json.loads(row['payload'])))


def permit_from_row(row):
    return TrialPermit(
        permit_id=row['permit_id'],
        trial_id=row['trial_id'],
        run_id=row['run_id'],
        beat=row['beat'],
        sample=row['sample'],
        request_id=row['request_id'],
        origins=origins_from_dicts(json.loads(row['origins'])),
    )


def permit_payload(permit):
    return {
        'permit_id': permit.permit_id,
        'trial_id': permit.trial_id,
        'run_id': permit.run_id,
        'beat': permit.beat,
        'sample': permit.sample,
        'request_id': permit.request_id,
        'origins': [
            {'source_id': origin.source_id, 'track': origin.track,
             'beat': origin.beat, 'offset': origin.offset}
            for origin in permit.origins
        ],
    }


def trial_run_view(connection, trial_run):
    position_row = connection.execute(
        'SELECT next_beat FROM air_positions WHERE run_id = ?', (trial_run.run_id,)
    ).fetchone()
    return {
        'kind': 'trial',
        'run_id': trial_run.run_id,
        'trial_id': trial_run.trial_id,
        'first_beat': trial_run.registration.first_beat,
        'last_beat': trial_run.registration.last_beat,
        'next_beat': None if position_row is None else position_row['next_beat'],
    }


def load_trial_air_run(connection, program, trial_id, run_id):
    # The registration is fixed in the program ledger; both identifiers must
    # match it exactly.  A dependency failure here surfaces as 503 with no local
    # state written.
    view = program.get_trial(trial_id)
    if view.get('run_id') != run_id:
        raise Problem(409, 'trial_air_run_mismatch', trial_id=trial_id, run_id=run_id)
    registration = TrialRegistration.from_dict(view)
    with transaction(connection):
        existing = connection.execute(
            'SELECT trial_id FROM trial_runs WHERE run_id = ?', (run_id,)
        ).fetchone()
        if existing is not None:
            if existing['trial_id'] != trial_id:
                raise Problem(409, 'trial_air_run_conflict', run_id=run_id)
            return {'trial_id': trial_id, 'run_id': run_id}
        if connection.execute('SELECT 1 FROM air_runs WHERE run_id = ?', (run_id,)).fetchone():
            raise Problem(409, 'air_run_kind_conflict', run_id=run_id)
        payload = encode(registration.to_dict())
        connection.execute(
            'INSERT INTO trial_runs (run_id, trial_id, payload) VALUES (?, ?, ?)',
            (run_id, trial_id, payload),
        )
        # Placeholder air_runs row keeps the shared position/receipt foreign
        # keys and the run lookup machinery intact; trial routes branch on
        # trial_runs first.
        connection.execute(
            'INSERT INTO air_runs (run_id, release_id, payload) VALUES (?, ?, ?)',
            (run_id, trial_id, payload),
        )
        start_air_position(connection, run_id, registration.first_beat)
    return {'trial_id': trial_id, 'run_id': run_id}


def get_trial_permit(connection, request_id):
    row = connection.execute(
        'SELECT * FROM trial_permits WHERE request_id = ?', (request_id,)
    ).fetchone()
    if row is None:
        raise Problem(404, 'unknown_trial_permit', request_id=request_id)
    return permit_from_row(row)


def sign_trial_permit(connection, program, body):
    trial_id = identifier(body.get('trial_id'), 'trial_id')
    beat = beat_number(body.get('beat'))
    sample = body.get('sample')
    if type(sample) is not int:
        raise Problem(400, 'invalid_sample', field='sample')
    request_id = identifier(body.get('request_id'), 'request_id')

    # Fresh registration view carries the current received take (if any).
    view = program.get_trial(trial_id)
    registration = TrialRegistration.from_dict(view)
    received = view.get('received_take')
    received_candidate_id = received['candidate_id'] if isinstance(received, dict) else None

    with transaction(connection):
        previous = connection.execute(
            'SELECT * FROM trial_permits WHERE request_id = ?', (request_id,)
        ).fetchone()
        if previous is not None:
            if (previous['trial_id'], previous['beat'], previous['sample']) != (
                trial_id, beat, sample
            ):
                raise Problem(409, 'trial_permit_request_conflict', request_id=request_id)
            permit = permit_from_row(previous)
        else:
            run_row = connection.execute(
                'SELECT run_id FROM trial_runs WHERE trial_id = ?', (trial_id,)
            ).fetchone()
            if run_row is None:
                raise Problem(409, 'trial_air_load_required', trial_id=trial_id)
            run_id = run_row['run_id']
            if registration.position(beat) is None:
                raise Problem(409, 'trial_beat_out_of_range', trial_id=trial_id, beat=beat,
                              first_beat=registration.first_beat, last_beat=registration.last_beat)
            beat_taken = connection.execute(
                'SELECT request_id FROM trial_permits WHERE trial_id = ? AND beat = ?',
                (trial_id, beat),
            ).fetchone()
            if beat_taken is not None:
                raise Problem(409, 'trial_permit_beat_conflict',
                              trial_id=trial_id, beat=beat, request_id=beat_taken['request_id'])
            permits = {
                row['beat']: row['sample']
                for row in connection.execute(
                    'SELECT beat, sample FROM trial_permits WHERE trial_id = ?', (trial_id,)
                )
            }
            constraints = dict(permits)
            constraints[beat] = sample
            feasible = feasible_candidates(registration, constraints, received_candidate_id)
            if not feasible:
                raise Problem(409, 'trial_constraint_conflict', trial_id=trial_id,
                              beat=beat, sample=sample, feasible=list(feasible))
            origins = registration.base_beats[registration.position(beat)].origins
            permit_id = 'pmt-' + uuid.uuid4().hex
            connection.execute('''
                INSERT INTO trial_permits
                    (request_id, permit_id, trial_id, run_id, beat, sample, origins)
                VALUES (?, ?, ?, ?, ?, ?, ?)
            ''', (request_id, permit_id, trial_id, run_id, beat, sample, encode(origins)))
            permit = TrialPermit(permit_id, trial_id, run_id, beat, sample,
                                 request_id, origins)

    # Reconcile the program-side mirror (idempotent by request id).  A failure
    # here leaves the signed permit committed locally; retrying the same
    # request id replays it and reconciles again.
    program.mirror_trial_permit(permit_payload(permit))
    return permit


def load_trial_permit(connection, trial_id, request_id):
    with transaction(connection):
        permit = get_trial_permit(connection, request_id)
        if permit.trial_id != trial_id:
            raise Problem(409, 'trial_permit_trial_conflict', request_id=request_id)
        connection.execute('''
            INSERT INTO trial_permit_loads (run_id, beat, request_id)
            VALUES (?, ?, ?)
            ON CONFLICT (run_id, beat) DO NOTHING
        ''', (permit.run_id, permit.beat, request_id))
    return permit


def play_trial_air_beat(connection, trial_run, run_id, beat, request_id):
    require_next_air_beat(connection, run_id, beat)
    row = connection.execute('''
        SELECT p.* FROM trial_permit_loads AS loaded
        JOIN trial_permits AS p ON p.request_id = loaded.request_id
        WHERE loaded.run_id = ? AND loaded.beat = ?
    ''', (run_id, beat)).fetchone()
    if row is None:
        # No loaded permit for the current beat: position and receipts stay put.
        raise Problem(409, 'trial_permit_not_loaded', run_id=run_id, beat=beat)
    permit = permit_from_row(row)
    if (permit.run_id != run_id or permit.trial_id != trial_run.trial_id
            or permit.beat != beat):
        raise Problem(409, 'trial_permit_binding_mismatch', run_id=run_id, beat=beat)
    receipt = AirReceipt(
        request_id=request_id,
        run_id=run_id,
        release_id=trial_run.trial_id,
        beat=beat,
        sample=permit.sample,
        origins=permit.origins,
        trial_id=trial_run.trial_id,
        permit_id=permit.permit_id,
    )
    record_air_receipt(connection, receipt)
    advance_air_position(connection, run_id, beat, trial_run.registration.last_beat)
    return receipt
