"""Closeout and provenance readback for two-beat clip trials.

The original ``/closeouts`` entry is reused.  When the air ledger says the run
is a trial run, the archive verifies across the read-only air and program
ledgers that both beats have redeemed loaded permits, that the whole reserved
take has actually been received and is compatible with every signed permit,
and that the base origins really exist in the program ledger.  The signed
field book keeps the actual public first receipts and the late received take
as separate sections.
"""

import json

from dataclasses import asdict

from station.air.receipts import list_air_receipts
from station.air.trials import permit_from_row
from station.db import Problem, encode, open_database, transaction
from station.sources.ingest import AudioBlock, IngestReceipt
from station.sources.readback import read_source_origin
from station.trial import TrialRegistration, clamp_public_sample


def trial_run_exists(air_db, run_id):
    with open_database(air_db, readonly=True) as air:
        row = air.execute(
            'SELECT 1 FROM trial_runs WHERE run_id = ?', (run_id,)
        ).fetchone()
    return row is not None


def _load_air_trial(air, run_id):
    run_row = air.execute(
        'SELECT trial_id, payload FROM trial_runs WHERE run_id = ?', (run_id,)
    ).fetchone()
    if run_row is None:
        return None
    registration = TrialRegistration.from_dict(json.loads(run_row['payload']))
    receipts = list_air_receipts(air, run_id)
    permit_rows = {
        row['beat']: row
        for row in air.execute(
            'SELECT * FROM trial_permits WHERE trial_id = ? ORDER BY beat',
            (registration.trial_id,),
        )
    }
    loaded_rows = {
        row['beat']: row['request_id']
        for row in air.execute(
            'SELECT beat, request_id FROM trial_permit_loads WHERE run_id = ?',
            (run_id,),
        )
    }
    return registration, receipts, permit_rows, loaded_rows


def closeout_trial(archive_connection, run_id, request_id, *, air_db, program_db):
    with open_database(air_db, readonly=True) as air, transaction(air, write=False):
        loaded = _load_air_trial(air, run_id)
        if loaded is None:
            return None
        air_registration, receipts, permit_rows, loaded_requests = loaded
        trial_id = air_registration.trial_id
        expected_beats = [air_registration.first_beat, air_registration.last_beat]
        actual_beats = [receipt.beat for receipt in receipts]
        missing = [beat for beat in expected_beats if beat not in set(actual_beats)]
        if missing or actual_beats != expected_beats:
            raise Problem(409, 'trial_closeout_incomplete', run_id=run_id, missing=missing)

        for receipt in receipts:
            if (receipt.run_id != run_id or receipt.trial_id != trial_id
                    or receipt.permit_id is None):
                raise Problem(409, 'trial_closeout_receipt_mismatch',
                              run_id=run_id, beat=receipt.beat)
            permit_row = permit_rows.get(receipt.beat)
            if permit_row is None or permit_row['permit_id'] != receipt.permit_id:
                raise Problem(409, 'trial_closeout_permit_missing',
                               run_id=run_id, beat=receipt.beat)
            if loaded_requests.get(receipt.beat) != permit_row['request_id']:
                raise Problem(409, 'trial_closeout_permit_not_loaded',
                               run_id=run_id, beat=receipt.beat)
            permit = permit_from_row(permit_row)
            if (permit.trial_id != trial_id or permit.run_id != run_id
                    or (permit.sample, permit.origins)
                    != (receipt.sample, receipt.origins)):
                raise Problem(409, 'trial_closeout_permit_mismatch',
                              run_id=run_id, beat=receipt.beat)

    with open_database(program_db, readonly=True) as program, transaction(program, write=False):
        trial_row = program.execute(
            'SELECT payload FROM trials WHERE trial_id = ?', (trial_id,)
        ).fetchone()
        if trial_row is None:
            raise Problem(409, 'trial_closeout_unknown_trial', trial_id=trial_id)
        registration = TrialRegistration.from_dict(json.loads(trial_row['payload']))

        take_row = program.execute(
            'SELECT candidate_id, samples FROM trial_takes WHERE trial_id = ?',
            (trial_id,),
        ).fetchone()
        if take_row is None:
            raise Problem(409, 'trial_take_not_received', trial_id=trial_id)
        candidate_id = take_row['candidate_id']
        take_samples = tuple(json.loads(take_row['samples']))
        if (candidate_id not in registration.candidates
                or take_samples != registration.candidates[candidate_id]):
            raise Problem(409, 'trial_closeout_take_incompatible', trial_id=trial_id)

        block_row = program.execute(
            'SELECT track, first_beat, samples FROM source_blocks WHERE source_id = ?',
            (registration.source_id,),
        ).fetchone()
        if block_row is None:
            raise Problem(409, 'trial_take_not_received', source_id=registration.source_id)
        block = AudioBlock(
            registration.source_id,
            block_row['track'],
            block_row['first_beat'],
            tuple(json.loads(block_row['samples'])),
        )
        if (block.track != registration.track
                or block.first_beat != registration.first_beat
                or block.samples != take_samples):
            raise Problem(409, 'trial_closeout_take_incompatible', trial_id=trial_id)

        # The received whole candidate must reproduce every redeemed permit
        # sample through the same unclamped-base-plus-candidate mix.
        for position, beat in enumerate(expected_beats):
            permit_sample = permit_rows[beat]['sample']
            mixed = clamp_public_sample(
                registration.base_beats[position].total + take_samples[position]
            )
            if mixed != permit_sample:
                raise Problem(409, 'trial_closeout_take_permit_conflict',
                               trial_id=trial_id, beat=beat)

        # Base origins used by the aired receipts must still resolve in the
        # program ledger; the late reserved take is deliberately not an origin.
        for receipt in receipts:
            for origin in receipt.origins:
                recorded = read_source_origin(
                    program, origin.source_id, origin.track, receipt.beat
                )
                if (recorded is None or origin.beat != receipt.beat
                        or recorded.offset != origin.offset):
                    raise Problem(409, 'trial_closeout_origin_unverified',
                                  source_id=origin.source_id, beat=receipt.beat)

        receipt = IngestReceipt(
            source_id=block.source_id,
            track=block.track,
            first_beat=block.first_beat,
            last_beat=block.last_beat,
            sample_count=len(block.samples),
        )
        received_take = {
            'trial_id': registration.trial_id,
            'candidate_id': candidate_id,
            'block': asdict(block),
            'receipt': asdict(receipt),
        }
        public_receipts = [asdict(receipt) for receipt in receipts]

    report = {
        'report_id': request_id,
        'run_id': run_id,
        'trial_id': trial_id,
        'public_receipts': public_receipts,
        'received_take': received_take,
    }
    archive_connection.execute(
        'INSERT INTO reports (report_id, run_id, payload) VALUES (?, ?, ?)',
        (request_id, run_id, encode(report)),
    )
    return request_id


def trial_origin_uses(report, source_id, program_db):
    """Actual base positions used by a trial report's aired receipts."""
    uses = []
    if not program_db:
        return uses
    with open_database(program_db, readonly=True) as program:
        for receipt in report.get('public_receipts', []):
            for origin in receipt.get('origins', []):
                if origin.get('source_id') != source_id:
                    continue
                recorded = read_source_origin(
                    program, source_id, origin['track'], receipt['beat']
                )
                if (recorded is None or origin.get('beat') != receipt['beat']
                        or recorded.offset != origin['offset']):
                    continue
                uses.append({
                    'source_id': recorded.source_id,
                    'track': recorded.track,
                    'beat': recorded.beat,
                    'offset': recorded.offset,
                    'source_sample': recorded.sample,
                    'request_id': receipt['request_id'],
                })
    return uses
