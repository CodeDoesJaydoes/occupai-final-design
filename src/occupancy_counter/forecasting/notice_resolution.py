"""Resolve presentation notices from saved reviews; never acknowledge hardware gaps."""
import json
import hashlib
import sqlite3
from pathlib import Path
from .collection import timestamp,stamp


def create_schema(db):
    db.execute('''CREATE TABLE IF NOT EXISTS sensor_notice_resolutions (
        node_id TEXT NOT NULL, epoch TEXT NOT NULL, revision INTEGER NOT NULL,
        issue_id TEXT NOT NULL, reviewed_at REAL NOT NULL, action_id INTEGER,
        PRIMARY KEY(node_id,epoch,revision,issue_id,reviewed_at))''')


def pending_gap_issues(root,room,start,now):
    """Expose closed unresolved reports immediately, including the ongoing bin."""
    path=Path(root)/'data/hardware/tablepulse.sqlite3'
    if not path.exists():return []
    try:
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as db:
            db.row_factory=sqlite3.Row
            rows=db.execute('''SELECT n.node_id,d.name,q.epoch,q.revision,g.first_received_at,g.end_ms
                FROM devices n JOIN doors d USING(door_id) JOIN sensor_quality q USING(node_id)
                JOIN sensor_quality_gaps g ON g.node_id=q.node_id AND g.epoch=q.epoch AND g.revision=q.revision
                WHERE d.room_id=? AND n.active=1 AND q.revision>q.acknowledged AND g.end_ms IS NOT NULL''',(room,)).fetchall()
        issues=[]
        for row in rows:
            at=timestamp(row['first_received_at'])
            if at is None or not start<=at<=now:continue
            period=int(at//300)*300
            key=hashlib.sha256((row['node_id']+':'+row['epoch']+':'+str(row['revision'])).encode()).hexdigest()[:24]
            issues.append(dict(issue_id='sensor-gap-'+key,kind='sensor_gap',
                title=(row['name'] or 'Doorway')+' · room count review',time=stamp(at),
                start=stamp(period),end=stamp(period+300),period_complete=period+300<=now,
                observation_time=None,evidence_at=at,
                reason='The sensor saved an incomplete-passage report. Mark it reviewed after checking the discrepancy.'))
        return issues
    except (sqlite3.Error,OSError,ValueError,TypeError,KeyError):return []


def sync_resolutions(root, planning, room, issues):
    """Bind completed reviews to closed gap revisions in their actual time period."""
    path=Path(root)/'data/hardware/tablepulse.sqlite3'
    if not path.exists():return
    try:
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as hardware:
            hardware.row_factory=sqlite3.Row
            gaps=hardware.execute('''SELECT n.node_id,q.epoch,q.revision,g.first_received_at,
                h.diagnostics FROM devices n JOIN doors d USING(door_id)
                JOIN device_health h USING(node_id) JOIN sensor_quality q USING(node_id)
                JOIN sensor_quality_gaps g ON g.node_id=q.node_id AND g.epoch=q.epoch AND g.revision=q.revision
                WHERE d.room_id=? AND n.active=1 AND q.revision>q.acknowledged AND g.end_ms IS NOT NULL''',(room,)).fetchall()
        rows=[]
        for gap in gaps:
            monitor=json.loads(gap['diagnostics']).get('quality',{})
            if (monitor.get('epoch')!=gap['epoch'] or monitor.get('revision')!=gap['revision']
                    or monitor.get('gap_end_ms') is None):continue
            first=timestamp(gap['first_received_at'])
            for issue in issues:
                review=issue.get('review') or {};at=review.get('created_at',0)
                if (issue.get('state') not in ('reviewed','cleared') or at<first
                        or issue.get('evidence_at',at)>at):continue
                if timestamp(issue['start'])<=first<timestamp(issue['end']):
                    rows.append((gap['node_id'],gap['epoch'],gap['revision'],issue['issue_id'],at,review.get('id')))
        if rows:
            with planning.connect() as db:
                db.executemany('INSERT OR IGNORE INTO sensor_notice_resolutions VALUES (?,?,?,?,?,?)',rows)
    except (sqlite3.Error,OSError,ValueError,TypeError,KeyError):
        # Missing legacy schemas or unreadable evidence cannot resolve a notice.
        return


def set_notice_state(root, nodes):
    """Add a display-only field. Raw uncertainty and forecast flags remain intact."""
    for node in nodes:
        quality=node['sensor_quality'];quality['notice_uncertain']=quality['uncertain']
    path=Path(root)/'data/analytics/planning.sqlite3'
    if not path.exists():return
    try:
        with sqlite3.connect(path.resolve().as_uri()+'?mode=ro',uri=True) as db:
            db.row_factory=sqlite3.Row
            for node in nodes:
                quality=node['sensor_quality'];monitor=quality.get('monitor') or {}
                if not quality['uncertain'] or monitor.get('gap_end_ms') is None:continue
                pending=quality.get('pending_gaps',[])
                if not pending:continue
                resolved=True
                for gap in pending:
                    matches=db.execute('SELECT * FROM sensor_notice_resolutions WHERE node_id=? AND epoch=? AND revision=?',
                                       (node['node_id'],gap['epoch'],gap['revision'])).fetchall()
                    valid=False
                    for row in matches:
                        latest=db.execute('SELECT id,state,created_at FROM review_queue_actions WHERE issue_id=? ORDER BY id DESC LIMIT 1',
                                          (row['issue_id'],)).fetchone()
                        reopened=latest and latest['state']=='open' and (
                            latest['id']>(row['action_id'] or 0) and latest['created_at']>=row['reviewed_at'])
                        if not reopened:valid=True;break
                    if not valid:resolved=False;break
                quality['notice_uncertain']=not resolved
    except (sqlite3.Error,OSError,ValueError,TypeError,KeyError):
        for node in nodes:node['sensor_quality']['notice_uncertain']=node['sensor_quality']['uncertain']
