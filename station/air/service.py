from station.air.load import init_air_loads, load_air_run, read_air_run
from station.air.playback import play_air_beat
from station.air.position import init_air_positions, read_air_position
from station.air.receipts import init_air_receipts, list_air_receipts
from station.air.trials import (
    find_trial_run,
    get_trial_permit,
    init_air_trials,
    load_trial_air_run,
    load_trial_permit,
    sign_trial_permit,
    trial_run_view,
)
from station.db import Problem, beat_number, identifier, open_database, transaction
from station.http import JsonHandler, StationServer
from station.program.service import ProgramClient


class AirHTTPHandler(JsonHandler):
    def dispatch(self, method, parts, body):
        with open_database(self.server.database) as connection:
            match (method, *parts):
                case ('POST', 'air-loads'):
                    run_id = identifier(body.get('run_id'), 'run_id')
                    release_id = identifier(body.get('release_id'), 'release_id')
                    edition = self.server.configuration.get_public_release(release_id)
                    return load_air_run(connection, run_id, edition)
                case ('POST', 'air-plays'):
                    run_id = identifier(body.get('run_id'), 'run_id')
                    beat = beat_number(body.get('beat'))
                    request_id = identifier(body.get('request_id'), 'request_id')
                    return play_air_beat(connection, run_id, beat, request_id)
                case ('GET', 'air-runs', run_id):
                    run_id = identifier(run_id, 'run_id')
                    trial_run = find_trial_run(connection, run_id)
                    if trial_run is not None:
                        return trial_run_view(connection, trial_run)
                    return read_air_run(connection, run_id)
                case ('GET', 'air-runs', run_id, 'position'):
                    return {'next_beat': read_air_position(connection, identifier(run_id, 'run_id'))}
                case ('GET', 'air-runs', run_id, 'receipts'):
                    run_id = identifier(run_id, 'run_id')
                    read_air_position(connection, run_id)
                    return {'receipts': list_air_receipts(connection, run_id)}
                case ('POST', 'trial-air-loads'):
                    trial_id = identifier(body.get('trial_id'), 'trial_id')
                    run_id = identifier(body.get('run_id'), 'run_id')
                    return load_trial_air_run(connection, self.server.configuration, trial_id, run_id)
                case ('POST', 'trial-permits'):
                    return sign_trial_permit(connection, self.server.configuration, body)
                case ('GET', 'trial-permits', request_id):
                    return get_trial_permit(connection, identifier(request_id, 'request_id'))
                case ('POST', 'trial-permit-loads'):
                    trial_id = identifier(body.get('trial_id'), 'trial_id')
                    request_id = identifier(body.get('request_id'), 'request_id')
                    return load_trial_permit(connection, trial_id, request_id)
                case _:
                    raise Problem(404, 'unknown_endpoint')


def init_air_database(database):
    with open_database(database) as connection, transaction(connection):
        init_air_loads(connection)
        init_air_positions(connection)
        init_air_receipts(connection)
        init_air_trials(connection)


def serve_air(database, program_url, port=0):
    program = ProgramClient(program_url)
    init_air_database(database)
    return StationServer(port, AirHTTPHandler, database, program)
