from contextlib import contextmanager
from threading import Event, Lock
import json

from station.db import Problem
from tests.support import Rehearsal


def trial_registration():
    return {
        "trial_id": "clip-trial",
        "run_id": "clip-run",
        "revision_id": "trial-base",
        "track": "late",
        "source_id": "clip-raw",
        "candidates": {"A": [20, -20], "B": [35, -30], "C": [-70, 40]},
    }


def seed(station):
    for track in ("floor", "late", "spare"):
        station.program.post("/tracks", {"track": track})
    station.record("floor", "floor-raw", 1, [130, 20])
    station.revision("trial-base", ["floor"], 1, 2)
    return trial_registration()


@contextmanager
def hold_success_reply(service, path, *, drop=False):
    server = service.server
    original = server.RequestHandlerClass
    arrived = Event()
    resume = Event()
    claim = Lock()

    class GatedHandler(original):
        def send_json(self, status, payload):
            if self.command == "POST" and self.path == path and status == 200:
                with claim:
                    first = not arrived.is_set()
                    if first:
                        arrived.set()
                if first and (not resume.wait(5) or drop):
                    self.close_connection = True
                    return
            super().send_json(status, payload)

    server.RequestHandlerClass = GatedHandler
    try:
        yield arrived, resume
    finally:
        resume.set()
        server.RequestHandlerClass = original


def expect_status(status, operation):
    try:
        operation()
    except Problem as problem:
        assert problem.status == status, (problem.status, problem.payload)
        return problem.payload
    raise AssertionError(f"expected HTTP {status}")


def main():
    with Rehearsal() as station:
        case = seed(station)
        station.revision("trial-missing", ["floor", "late"], 1, 2)
        missing = expect_status(409, lambda: station.release("trial-missing", "try-full"))
        assert missing["missing"] == [{"track": "late", "beat": 1}, {"track": "late", "beat": 2}]
        release_id = station.release(case["revision_id"], "floor-release")
        run_id = case["run_id"]
        source_id = case["source_id"]
        station.load_air(release_id, run_id)
        first = station.air_play(1, "play-1", run_id)
        c = case["candidates"]["C"]
        take = station.record(case["track"], source_id, 1, c)
        second = station.air_play(2, "play-2", run_id)
        assert take["block"]["samples"] == c
        assert take["receipt"]["sample_count"] == 2
        assert [first["sample"], second["sample"]] == [100, 20]
        report_id = station.closeout(run_id=run_id)
        report = station.archive.get(f"/reports/{report_id}")
        assert report["public_receipts"] == [first, second]
        assert station.archive.get(f"/reports/{report_id}/origins/{source_id}") == {"uses": []}
        print(json.dumps({"missing": missing["missing"], "ordinary_take": take["block"],
                          "ordinary_on_air": [first["sample"], second["sample"]],
                          "report_id": report_id}, ensure_ascii=False))


if __name__ == "__main__":
    main()
