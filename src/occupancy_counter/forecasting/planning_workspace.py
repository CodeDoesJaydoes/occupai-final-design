"""Select the populated Planning workspace inside the ordinary OccupAI server.

Planning inputs and their fixed display clock stay distinct from physical sensor
observations and their automatic source-quality decisions.
"""
import json
from pathlib import Path
import time

from .collection import timestamp


class PlanningWorkspace:
    def __init__(self, server, root):
        self.server=server
        path=Path(root)/'config/planning_workspace.json'
        self.defaults={}
        self.snapshot=None
        if not path.exists():return
        config=json.loads(path.read_text())
        data_root=(Path(root)/config['data_root']).resolve()
        if not data_root.is_relative_to((Path(root)/'data').resolve()):
            raise ValueError('Planning workspace must be inside project data.')
        if not (data_root/'CONTEXT.json').is_file():raise ValueError('Planning workspace provenance is missing.')
        self.defaults=config['defaults']
        self.snapshot=timestamp(config['snapshot_time'])
        from occupancy_counter.ui.analytics import Analytics
        from .planning import Planning
        from .assisted_review import AssistedReview
        from .automatic_review import AutomaticReview
        self.analytics=Analytics(data_root)
        self.planning=Planning(data_root,self.analytics.collection)
        self.assisted=AssistedReview(data_root,self.analytics,self.planning)
        self.automatic=AutomaticReview(data_root,self.analytics,self.planning,self.assisted)

    def selected(self, params):
        return bool(self.defaults and params.get('regime')==self.defaults['regime']
                    and params.get('room','room-1')==self.defaults['room']
                    and params.get('source','sensor')==self.defaults['source'])

    def components(self, params):
        if self.selected(params):return self.planning,self.assisted,self.automatic,{'now':self.snapshot}
        return self.server.planning,self.server.count_review,self.server.automatic_review,{}

    def report(self, params):
        planning,_,_,clock=self.components(params)
        result=planning.report(**params,**clock)
        groups={r['regime'] for r in self.server.planning.records(params.get('room','room-1'),time.time(),'review')
                if r['source']==params.get('source','sensor') and r['target']==params.get('target','people_present')}
        if self.defaults:groups.add(self.defaults['regime'])
        result['available_source_groups']=sorted(groups)
        return result

    def count_report(self, method, params):
        _,assisted,_,clock=self.components(params)
        return getattr(assisted,method)(**params,**clock)

    def review_report(self, params):
        _,_,automatic,clock=self.components(params)
        args={k:v for k,v in params.items() if k!='regime'}
        return automatic.issues(**args,**clock)

    def import_records(self, records):
        if not isinstance(records,list):return self.server.planning.import_records(records)
        selected=[self.selected(r) if isinstance(r,dict) else False for r in records]
        if any(selected) and not all(selected):raise ValueError('Import one Planning workspace per batch.')
        planning,_,_,clock=self.components(records[0] if records else {})
        return planning.import_records(records,**clock)

    def issue(self,payload):
        planning,_,_,clock=self.components(payload)
        return planning.issue(payload,**clock)

    def review_mutation(self,path,payload):
        _,_,automatic,clock=self.components(payload)
        if 'review-issues' in path:payload={k:v for k,v in payload.items() if k!='regime'}
        if path.endswith('/bulk'):return automatic.bulk_review(payload,**clock)
        if path.endswith('/clear'):return automatic.clear_issues(payload,**clock)
        if path.endswith('review-issues'):return automatic.review_issue(payload,**clock)
        return automatic.save_result(payload,period=path.endswith('count-period'),**clock)
