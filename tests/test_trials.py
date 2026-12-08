import unittest
from concurrent.futures import ThreadPoolExecutor

from station.db import Problem
from station.trial import TrialRegistration, feasible_candidates
from trial_probe import expect_status, hold_success_reply, seed as trial_seed, trial_registration
from tests.support import StationCase, origin_ids


def dropped_post(testcase, service, path, body):
    """Perform a POST whose 200 reply is dropped after the server commits."""
    with hold_success_reply(service, path, drop=True) as (arrived, resume):
        with ThreadPoolExecutor(max_workers=1) as pool:
            future = pool.submit(service.post, path, body)
            testcase.assertTrue(arrived.wait(5))
            resume.set()
            with testcase.assertRaises(Problem) as caught:
                future.result(timeout=10)
    testcase.assertEqual(caught.exception.status, 503)
    testcase.assertEqual(caught.exception.payload['error'], 'service_unavailable')


def register_fixture(station):
    case = trial_seed(station)
    registered = station.program.post('/trials', case)
    return case, registered


class TrialRegistrationTests(StationCase):
    def test_seed_registration_fixes_base_totals_and_candidates(self):
        station = self.station
        case, registered = register_fixture(station)
        self.assertEqual(registered, {
            'trial_id': 'clip-trial', 'run_id': 'clip-run',
            'first_beat': 1, 'last_beat': 2,
        })
        # Same parameters replay the fixed registration.
        self.assertEqual(station.program.post('/trials', case), registered)
        view = station.program.get('/trials/clip-trial')
        self.assertEqual(view['candidates'], case['candidates'])
        self.assertIsNone(view['received_take'])
        self.assertEqual([beat['beat'] for beat in view['base_beats']], [1, 2])
        # The base keeps the UNCLAMPED sums: 130 and 20.
        self.assertEqual([beat['total'] for beat in view['base_beats']], [130, 20])
        self.assertEqual(view['base_beats'][0]['origins'], [
            {'source_id': 'floor-raw', 'track': 'floor', 'beat': 1, 'offset': 0}])
        self.assertEqual(view['base_beats'][1]['origins'], [
            {'source_id': 'floor-raw', 'track': 'floor', 'beat': 2, 'offset': 1}])
        # Changing any fixed parameter is a 409 with no new registration.
        with self.expect_problem(409, 'trial_registration_conflict'):
            station.program.post('/trials', dict(case, candidates={'A': [1, 2]}))
        with self.expect_problem(409, 'trial_registration_conflict'):
            station.program.post('/trials', dict(case, source_id='other-raw'))

    def test_registration_qualification_matrix(self):
        station = self.station
        trial_seed(station)
        base = trial_registration()
        station.revision('trial-missing', ['floor', 'late'], 1, 2)
        with self.expect_problem(409, 'missing_required_samples', missing=[
                {'track': 'late', 'beat': 1}, {'track': 'late', 'beat': 2}]):
            station.program.post('/trials', dict(
                base, trial_id='missing-trial', revision_id='trial-missing',
                track='spare', source_id='missing-raw'))
        station.revision('one-beat', ['floor'], 1, 1)
        with self.expect_problem(409, 'trial_revision_not_two_beats'):
            station.program.post('/trials', dict(
                base, trial_id='one-beat-trial', revision_id='one-beat',
                track='spare', source_id='one-raw'))
        with self.expect_problem(409, 'trial_track_in_base_arrangement'):
            station.program.post('/trials', dict(
                base, trial_id='in-base-trial', track='floor', source_id='in-base-raw'))
        with self.expect_problem(404, 'unknown_track'):
            station.program.post('/trials', dict(
                base, trial_id='ghost-trial', track='ghost-track', source_id='ghost-raw'))
        with self.expect_problem(404, 'unknown_revision'):
            station.program.post('/trials', dict(
                base, trial_id='no-rev-trial', revision_id='does-not-exist'))
        with self.expect_problem(400, 'candidates_required'):
            station.program.post('/trials', dict(base, trial_id='empty-cand', candidates={}))
        with self.expect_problem(400, 'invalid_candidate_samples'):
            station.program.post('/trials', dict(base, trial_id='short-cand',
                                                 candidates={'A': [1]}))
        with self.expect_problem(400, 'invalid_candidate_samples'):
            station.program.post('/trials', dict(base, trial_id='bool-cand',
                                                 candidates={'A': [True, 2]}))
        # The reserved source number is still unrecorded.
        expect_status(404, lambda: station.program.get('/source-blocks/clip-raw'))

    def test_reserved_track_and_source_block_ordinary_ingest(self):
        station = self.station
        case, _ = register_fixture(station)
        # Ordinary ingestion using the reserved track with a fresh number is 409.
        expect_status(409, lambda: station.record('late', 'other-raw', 1, [1, 2]))
        # Ordinary ingestion using the reserved source number on another track is 409.
        expect_status(409, lambda: station.record('spare', 'clip-raw', 1, [1, 2]))
        # Same reserved items through the ordinary endpoint never become a block.
        expect_status(404, lambda: station.program.get('/source-blocks/other-raw'))
        expect_status(404, lambda: station.program.get('/source-blocks/clip-raw'))
        # The third registered track remains usable for ordinary recording.
        block = station.record('spare', 'spare-ordinary', 1, [7])
        self.assertEqual(block['block']['samples'], [7])


class TrialAirPermitTests(StationCase):
    def _ready(self):
        station = self.station
        case, _ = register_fixture(station)
        loaded = station.air.post('/trial-air-loads',
                                  {'trial_id': case['trial_id'], 'run_id': case['run_id']})
        self.assertEqual(loaded, {'trial_id': 'clip-trial', 'run_id': 'clip-run'})
        # Replay of the trial field load.
        self.assertEqual(station.air.post('/trial-air-loads',
                                          {'trial_id': case['trial_id'], 'run_id': case['run_id']}),
                         loaded)
        return case

    def test_trial_load_binding_and_kind_separation(self):
        station = self.station
        case = self._ready()
        # trial_id/run_id must match the registration.
        with self.expect_problem(409, 'trial_air_run_mismatch'):
            station.air.post('/trial-air-loads',
                             {'trial_id': case['trial_id'], 'run_id': 'wrong-run'})
        # A trial-loaded run cannot take an ordinary release field.
        release_id = station.release(case['revision_id'], 'floor-release')
        with self.expect_problem(409, 'air_run_release_conflict'):
            station.load_air(release_id, case['run_id'])

        # A second trial whose registered run is ordinary-loaded first cannot
        # be swapped into the trial field either.
        second_body = dict(trial_registration(), trial_id='clip-trial-2',
                           run_id='shared-run', track='spare', source_id='clip-raw-2')
        self.assertEqual(station.program.post('/trials', second_body), {
            'trial_id': 'clip-trial-2', 'run_id': 'shared-run',
            'first_beat': 1, 'last_beat': 2})
        station.load_air(release_id, 'shared-run')
        with self.expect_problem(409, 'air_run_kind_conflict'):
            station.air.post('/trial-air-loads',
                             {'trial_id': 'clip-trial-2', 'run_id': 'shared-run'})
        # The failed trial load leaves no trial field behind; the ordinary run
        # still answers its position query.
        self.assertEqual(station.air.get('/air-runs/shared-run/position'),
                         {'next_beat': 1})

    def test_permit_sign_replay_conflict_and_load_requirements(self):
        station = self.station
        self._ready()
        body = {'trial_id': 'clip-trial', 'beat': 1, 'sample': 100, 'request_id': 'permit-1'}
        permit = station.air.post('/trial-permits', body)
        self.assertEqual(set(permit), {
            'permit_id', 'trial_id', 'run_id', 'beat', 'sample', 'request_id', 'origins'})
        self.assertEqual(permit['run_id'], 'clip-run')
        self.assertEqual(permit['origins'], [
            {'source_id': 'floor-raw', 'track': 'floor', 'beat': 1, 'offset': 0}])
        # Same request with same parameters replays the identical permit.
        self.assertEqual(station.air.post('/trial-permits', body), permit)
        # Same request id with changed parameters is 409 and adds nothing.
        with self.expect_problem(409, 'trial_permit_request_conflict'):
            station.air.post('/trial-permits', dict(body, sample=99))
        # The same beat cannot be re-signed under another request number.
        with self.expect_problem(409, 'trial_permit_beat_conflict'):
            station.air.post('/trial-permits',
                             {'trial_id': 'clip-trial', 'beat': 1, 'sample': 100,
                              'request_id': 'permit-1b'})
        # Unknown permit lookup is 404.
        with self.expect_problem(404, 'unknown_trial_permit'):
            station.air.get('/trial-permits/missing')
        # Loading an unknown permit / wrong trial is 404/409.
        with self.expect_problem(404, 'unknown_trial_permit'):
            station.air.post('/trial-permit-loads',
                             {'trial_id': 'clip-trial', 'request_id': 'missing'})
        with self.expect_problem(409, 'trial_permit_trial_conflict'):
            station.air.post('/trial-permit-loads',
                             {'trial_id': 'other-trial', 'request_id': 'permit-1'})
        # Playing the current beat without a loaded permit fails and leaves
        # position and receipts untouched.
        with self.expect_problem(409, 'trial_permit_not_loaded', beat=1):
            station.air_play(1, 'play-1', 'clip-run')
        self.assertEqual(station.air.get('/air-runs/clip-run/position'),
                         {'next_beat': 1})
        self.assertEqual(station.air.get('/air-runs/clip-run/receipts')['receipts'], [])
        # Load the permit; the same load call is idempotent.
        loaded = station.air.post('/trial-permit-loads',
                                  {'trial_id': 'clip-trial', 'request_id': 'permit-1'})
        self.assertEqual(loaded, permit)
        self.assertEqual(station.air.post('/trial-permit-loads',
                                          {'trial_id': 'clip-trial', 'request_id': 'permit-1'}),
                         permit)
        receipt = station.air_play(1, 'play-1', 'clip-run')
        self.assertEqual(receipt['sample'], 100)
        self.assertEqual(receipt['permit_id'], permit['permit_id'])
        self.assertEqual(receipt['trial_id'], 'clip-trial')
        # Out-of-order beat is rejected.
        with self.expect_problem(409, 'air_beat_out_of_order', next_beat=2):
            station.air_play(1, 'play-1-again', 'clip-run')

    def test_permit_sample_must_be_realizable_by_a_candidate(self):
        station = self.station
        self._ready()
        # Beat 2 sample 60 is only produced by C at beat 2, but C cannot also
        # satisfy the already signed beat-1 sample 100 (C beat 1 mixes to 60).
        station.air.post('/trial-permits',
                         {'trial_id': 'clip-trial', 'beat': 1, 'sample': 100,
                          'request_id': 'permit-1'})
        with self.expect_problem(409, 'trial_constraint_conflict'):
            station.air.post('/trial-permits',
                             {'trial_id': 'clip-trial', 'beat': 2, 'sample': 60,
                              'request_id': 'permit-bad'})
        with self.expect_problem(404, 'unknown_trial_permit'):
            station.air.get('/trial-permits/permit-bad')


class TrialScenarioOneTests(StationCase):
    """README 请求样例 first handling: A survives the dropped permit reply,
    B is rejected once the beat-2 zero permit constrains the take."""

    def test_scenario_a_with_dropped_permit_and_play_replies(self):
        station = self.station
        case, _ = register_fixture(station)
        station.air.post('/trial-air-loads',
                         {'trial_id': case['trial_id'], 'run_id': case['run_id']})
        p1 = station.air.post('/trial-permits',
                              {'trial_id': 'clip-trial', 'beat': 1, 'sample': 100,
                               'request_id': 'permit-1'})
        station.air.post('/trial-permit-loads',
                         {'trial_id': 'clip-trial', 'request_id': 'permit-1'})
        first = station.air_play(1, 'play-1', 'clip-run')
        self.assertEqual(first['sample'], 100)
        self.assertEqual(first['origins'][0]['source_id'], 'floor-raw')

        # The opening conflict: C's synthesized beat 1 is only 60.
        expect_status(409, lambda: station.program.post('/trial-takes', {
            'trial_id': 'clip-trial', 'candidate_id': 'C', 'samples': [-70, 40]}))
        expect_status(409, lambda: station.air.post('/trial-permits', {
            'trial_id': 'clip-trial', 'beat': 2, 'sample': 60,
            'request_id': 'permit-c-60'}))
        self.assertEqual(station.air.get('/air-runs/clip-run/receipts')['receipts'], [first])

        # Sign beat 2 as 0 (only candidate A remains globally feasible) and lose
        # the success reply after the permit is committed.
        dropped_post(self, station.air, '/trial-permits', {
            'trial_id': 'clip-trial', 'beat': 2, 'sample': 0, 'request_id': 'permit-2'})

        # The signed zero permit now constrains receipt: B's beat 2 mixes to -10.
        expect_status(409, lambda: station.program.post('/trial-takes', {
            'trial_id': 'clip-trial', 'candidate_id': 'B', 'samples': [35, -30]}))

        # Recover the committed permit by its original request number, load it.
        permit_two = station.air.get('/trial-permits/permit-2')
        self.assertEqual((permit_two['beat'], permit_two['sample']), (2, 0))
        self.assertEqual(permit_two['origins'], [
            {'source_id': 'floor-raw', 'track': 'floor', 'beat': 2, 'offset': 1}])
        self.assertEqual(station.air.post('/trial-permit-loads', {
            'trial_id': 'clip-trial', 'request_id': 'permit-2'}), permit_two)

        # Orchestration stops; the original air entry still plays the loaded permit.
        station.program.stop()
        dropped_post(self, station.air, '/air-plays',
                     {'run_id': 'clip-run', 'beat': 2, 'request_id': 'play-2'})
        # Same ledger reopened: the original request id returns the same first receipt.
        station.reopen_air()
        second = station.air_play(2, 'play-2', 'clip-run')
        self.assertEqual(second['sample'], 0)
        self.assertEqual(second['permit_id'], permit_two['permit_id'])
        receipts = station.air.get('/air-runs/clip-run/receipts')['receipts']
        self.assertEqual(receipts, [first, second])
        self.assertEqual(station.air.get('/air-runs/clip-run/position'),
                         {'next_beat': None})

        # Both beats played but the whole take is missing: closeout stays 409.
        expect_status(409, lambda: station.closeout(request_id='close-clip',
                                                  run_id='clip-run'))

        # Orchestration is back; receive A with the original candidate values.
        station.reopen_program()
        take_a = station.program.post('/trial-takes', {
            'trial_id': 'clip-trial', 'candidate_id': 'A', 'samples': [20, -20]})
        self.assertEqual(take_a['candidate_id'], 'A')
        self.assertEqual(take_a['block']['samples'], [20, -20])
        self.assertEqual(take_a['receipt'], {
            'source_id': 'clip-raw', 'track': 'late', 'first_beat': 1,
            'last_beat': 2, 'sample_count': 2})
        self.assertEqual(station.program.get('/source-blocks/clip-raw'),
                         take_a['block'])

        report_id = station.closeout(request_id='close-clip', run_id='clip-run')
        self.assertEqual(report_id, 'close-clip')
        report = station.archive.get(f'/reports/{report_id}')
        self.assertEqual(set(report), {'report_id', 'run_id', 'trial_id',
                                        'public_receipts', 'received_take'})
        self.assertEqual(report['trial_id'], 'clip-trial')
        self.assertEqual([item['sample'] for item in report['public_receipts']], [100, 0])
        self.assertEqual(report['public_receipts'], [first, second])
        self.assertEqual(report['received_take'], take_a)

        floor_uses = station.archive.get(
            f'/reports/{report_id}/origins/floor-raw')['uses']
        self.assertEqual([(u['beat'], u['offset'], u['source_sample']) for u in floor_uses],
                         [(1, 0, 130), (2, 1, 20)])
        self.assertEqual([u['request_id'] for u in floor_uses], ['play-1', 'play-2'])
        # The late reserved original is listed as the take, never as an aired origin.
        self.assertEqual(station.archive.get(
            f'/reports/{report_id}/origins/clip-raw')['uses'], [])

        # Signed field book is replayed verbatim with the original closeout number.
        self.assertEqual(station.closeout(request_id='close-clip', run_id='clip-run'),
                         report_id)
        self.assertEqual(station.archive.get(f'/reports/{report_id}'), report)

        # The signed trial book and its origin uses survive an archive restart.
        station.reopen_archive()
        self.assertEqual(station.archive.get(f'/reports/{report_id}'), report)
        self.assertEqual(station.archive.get(
            f'/reports/{report_id}/origins/floor-raw')['uses'], floor_uses)


class TrialScenarioTwoTests(StationCase):
    """README 请求样例 second handling: B is received first (reply lost),
    beat 2 zero conflicts, beat -10 signs, idempotent take replay, A conflicts."""

    def test_scenario_b_take_first_then_minus_ten_permit(self):
        station = self.station
        case, _ = register_fixture(station)
        station.air.post('/trial-air-loads',
                         {'trial_id': case['trial_id'], 'run_id': case['run_id']})
        p1 = station.air.post('/trial-permits',
                              {'trial_id': 'clip-trial', 'beat': 1, 'sample': 100,
                               'request_id': 'permit-1'})
        station.air.post('/trial-permit-loads',
                         {'trial_id': 'clip-trial', 'request_id': 'permit-1'})
        first = station.air_play(1, 'play-1', 'clip-run')
        self.assertEqual(first['sample'], 100)

        # Submit B as the first whole take and lose the success reply.
        dropped_post(self, station.program, '/trial-takes', {
            'trial_id': 'clip-trial', 'candidate_id': 'B', 'samples': [35, -30]})
        self.assertEqual(station.program.get('/source-blocks/clip-raw')['samples'],
                         [35, -30])

        # With B fixed, beat 2 sample 0 (candidate A's output) is impossible.
        expect_status(409, lambda: station.air.post('/trial-permits', {
            'trial_id': 'clip-trial', 'beat': 2, 'sample': 0,
            'request_id': 'permit-zero'}))
        with self.expect_problem(404, 'unknown_trial_permit'):
            station.air.get('/trial-permits/permit-zero')

        # Beat 2 sample -10 is exactly B's mixed second beat (20 + -30).
        p2 = station.air.post('/trial-permits',
                              {'trial_id': 'clip-trial', 'beat': 2, 'sample': -10,
                               'request_id': 'permit-2'})
        self.assertEqual(p2['sample'], -10)
        station.air.post('/trial-permit-loads',
                         {'trial_id': 'clip-trial', 'request_id': 'permit-2'})
        second = station.air_play(2, 'play-2', 'clip-run')
        self.assertEqual(second['sample'], -10)
        self.assertEqual(second['permit_id'], p2['permit_id'])

        # Same take parameters recover the original receipt/block.
        take_b = station.program.post('/trial-takes', {
            'trial_id': 'clip-trial', 'candidate_id': 'B', 'samples': [35, -30]})
        self.assertEqual(take_b['candidate_id'], 'B')
        self.assertEqual(take_b['block']['samples'], [35, -30])
        # Changing the delivered candidate after first receipt is 409 with no change.
        expect_status(409, lambda: station.program.post('/trial-takes', {
            'trial_id': 'clip-trial', 'candidate_id': 'A', 'samples': [20, -20]}))
        self.assertEqual(station.program.get('/source-blocks/clip-raw')['samples'],
                         [35, -30])

        report_id = station.closeout(request_id='close-s2', run_id='clip-run')
        report = station.archive.get(f'/reports/{report_id}')
        self.assertEqual([item['sample'] for item in report['public_receipts']],
                         [100, -10])
        self.assertEqual(report['public_receipts'], [first, second])
        self.assertEqual(report['received_take'], take_b)
        floor_uses = station.archive.get(
            f'/reports/{report_id}/origins/floor-raw')['uses']
        self.assertEqual([(u['beat'], u['offset'], u['source_sample']) for u in floor_uses],
                         [(1, 0, 130), (2, 1, 20)])
        self.assertEqual(station.archive.get(
            f'/reports/{report_id}/origins/clip-raw')['uses'], [])


class OpeningConflictTests(StationCase):
    def test_c_synthesized_first_beat_sixty_cannot_follow_hundred(self):
        station = self.station
        case, _ = register_fixture(station)
        station.air.post('/trial-air-loads',
                         {'trial_id': case['trial_id'], 'run_id': case['run_id']})
        station.air.post('/trial-permits',
                         {'trial_id': 'clip-trial', 'beat': 1, 'sample': 100,
                          'request_id': 'permit-1'})
        station.air.post('/trial-permit-loads',
                         {'trial_id': 'clip-trial', 'request_id': 'permit-1'})
        aired = station.air_play(1, 'play-1', 'clip-run')
        self.assertEqual(aired['sample'], 100)
        # C's first beat is clamp(130 + -70) = 60, which conflicts with the
        # already signed and broadcast 100; no block or take state is created.
        payload = expect_status(409, lambda: station.program.post('/trial-takes', {
            'trial_id': 'clip-trial', 'candidate_id': 'C', 'samples': [-70, 40]}))
        self.assertEqual(payload['error'], 'trial_constraint_conflict')
        expect_status(404, lambda: station.program.get('/source-blocks/clip-raw'))
        view = station.program.get('/trials/clip-trial')
        self.assertIsNone(view['received_take'])


class TrialBaseShapeTests(StationCase):
    def test_zero_based_range_and_muted_components_are_excluded(self):
        station = self.station
        for track in ('floor', 'host', 'late'):
            station.program.post('/tracks', {'track': track})
        station.record('floor', 'floor-zero', 0, [100, 0])
        station.record('host', 'host-zero', 0, [5, -50])
        station.revision('trial-zero', ['floor', 'host'], 0, 1,
                         [{'track': 'host', 'first_beat': 1, 'last_beat': 1}])
        body = {
            'trial_id': 'zero-trial', 'run_id': 'zero-run', 'revision_id': 'trial-zero',
            'track': 'late', 'source_id': 'zero-raw',
            'candidates': {'X': [-5, 10]}}
        registered = station.program.post('/trials', body)
        self.assertEqual(registered, {'trial_id': 'zero-trial', 'run_id': 'zero-run',
                                      'first_beat': 0, 'last_beat': 1})
        view = station.program.get('/trials/zero-trial')
        self.assertEqual([b['total'] for b in view['base_beats']], [105, 0])
        self.assertEqual([[o['source_id'] for o in b['origins']] for b in view['base_beats']],
                         [['floor-zero', 'host-zero'], ['floor-zero']])

        station.air.post('/trial-air-loads',
                         {'trial_id': 'zero-trial', 'run_id': 'zero-run'})
        p0 = station.air.post('/trial-permits', {
            'trial_id': 'zero-trial', 'beat': 0, 'sample': 100, 'request_id': 'z-p0'})
        station.air.post('/trial-permit-loads',
                         {'trial_id': 'zero-trial', 'request_id': 'z-p0'})
        played0 = station.air_play(0, 'z-play-0', 'zero-run')
        self.assertEqual(played0['sample'], 100)  # clamp(105 + -5)
        self.assertEqual(origin_ids(played0), ['floor-zero', 'host-zero'])

        p1 = station.air.post('/trial-permits', {
            'trial_id': 'zero-trial', 'beat': 1, 'sample': 10, 'request_id': 'z-p1'})
        station.air.post('/trial-permit-loads',
                         {'trial_id': 'zero-trial', 'request_id': 'z-p1'})
        played1 = station.air_play(1, 'z-play-1', 'zero-run')
        self.assertEqual(played1['sample'], 10)  # muted host absent: 0 + 10
        self.assertEqual(origin_ids(played1), ['floor-zero'])
        self.assertEqual([o['beat'] for o in played1['origins']], [1])

        take = station.program.post('/trial-takes', {
            'trial_id': 'zero-trial', 'candidate_id': 'X', 'samples': [-5, 10]})
        self.assertEqual(take['block']['first_beat'], 0)
        report_id = station.closeout(request_id='z-close', run_id='zero-run')
        report = station.archive.get(f'/reports/{report_id}')
        self.assertEqual([r['sample'] for r in report['public_receipts']], [100, 10])
        self.assertEqual(report['received_take'], take)
        floor_uses = station.archive.get(
            f'/reports/{report_id}/origins/floor-zero')['uses']
        self.assertEqual([(u['beat'], u['offset'], u['source_sample']) for u in floor_uses],
                         [(0, 0, 100), (1, 1, 0)])
        host_uses = station.archive.get(
            f'/reports/{report_id}/origins/host-zero')['uses']
        self.assertEqual([(u['beat'], u['offset'], u['source_sample']) for u in host_uses],
                         [(0, 0, 5)])
        self.assertEqual(station.archive.get(
            f'/reports/{report_id}/origins/zero-raw')['uses'], [])


class FeasibilityEngineTests(unittest.TestCase):
    def test_seed_candidate_mixes_and_global_feasibility(self):
        from station.trial import TrialBaseBeat
        reg = TrialRegistration(
            trial_id='clip-trial', run_id='clip-run', revision_id='trial-base',
            track='late', source_id='clip-raw', first_beat=1, last_beat=2,
            candidates={'A': (20, -20), 'B': (35, -30), 'C': (-70, 40)},
            base_beats=(TrialBaseBeat(1, 130, ()), TrialBaseBeat(2, 20, ())),
        )
        # Unclamped base sum plus candidate, clamped once.
        self.assertEqual(reg.mixed_sample(1, 'A'), 100)   # 130+20=150 -> 100
        self.assertEqual(reg.mixed_sample(2, 'A'), 0)    # 20-20
        self.assertEqual(reg.mixed_sample(1, 'B'), 100)   # 130+35=165 -> 100
        self.assertEqual(reg.mixed_sample(2, 'B'), -10)  # 20-30
        self.assertEqual(reg.mixed_sample(1, 'C'), 60)   # 130-70
        self.assertEqual(reg.mixed_sample(2, 'C'), 60)    # 20+40
        # Beat 1 = 100 leaves A and B.
        self.assertEqual(feasible_candidates(reg, {1: 100}), ('A', 'B'))
        # Adding beat 2 = 0 leaves only A.
        self.assertEqual(feasible_candidates(reg, {1: 100, 2: 0}), ('A',))
        # Beat 2 = -10 leaves only B.
        self.assertEqual(feasible_candidates(reg, {1: 100, 2: -10}), ('B',))
        # Beat 1 = 60 leaves only C, but beat 2 = 60 then keeps C alone.
        self.assertEqual(feasible_candidates(reg, {1: 60}), ('C',))
        self.assertEqual(feasible_candidates(reg, {1: 60, 2: 60}), ('C',))
        # Contradictory signed samples leave no whole candidate.
        self.assertEqual(feasible_candidates(reg, {1: 100, 2: 60}), ())
        # A received take fixes the single candidate that must match permits.
        self.assertEqual(
            feasible_candidates(reg, {1: 100, 2: 0}, received_candidate_id='B'), ())
        self.assertEqual(
            feasible_candidates(reg, {1: 100, 2: -10}, received_candidate_id='B'), ('B',))
