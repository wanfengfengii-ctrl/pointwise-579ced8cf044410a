import json

from station.archive.closeout import Report
from station.archive.provenance import OriginUse
from station.archive.trial_closeout import trial_origin_uses
from station.db import Problem


def archive_read(connection, report_id):
    row = connection.execute('SELECT payload FROM reports WHERE report_id = ?',
                             (report_id,)).fetchone()
    if row is None:
        raise Problem(404, 'unknown_report', report_id=report_id)
    payload = json.loads(row['payload'])
    if isinstance(payload, dict) and payload.get('trial_id') and 'received_take' in payload:
        return payload
    return Report(**payload)


def find_report_origin_uses(connection, report_id, source_id, program_db=None):
    report = archive_read(connection, report_id)
    if isinstance(report, dict):
        return trial_origin_uses(report, source_id, program_db)
    return tuple(OriginUse(**item) for item in report.origin_uses
                 if item['source_id'] == source_id)
