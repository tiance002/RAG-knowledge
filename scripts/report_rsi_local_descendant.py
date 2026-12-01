"""Read DEV60 pilot parent and descendant receipts from the same scheduler ledger."""
from hashlib import sha256
import json
from pathlib import Path
import sys

from rsik.scheduling_jobs import Jobs


GRADES = {'INCORRECT':0,'CORE_ONLY':1,'COMPLETE_CORRECT':2}


def observed_qa(job):
    if job is None or job['status']!='DONE':
        return None
    receipt=job['result']['receipt']
    input_tokens=output_tokens=unknown=0
    for wire in receipt['observations']['provider']:
        usage=(wire.get('receipt') or {}).get('usage')
        if usage is None:
            unknown+=1
        else:
            input_tokens+=usage['input_tokens']
            output_tokens+=usage['output_tokens']
    return {'retrieval_deadline_seconds':receipt['effective_retrieval_deadline_seconds'],
            'qa_receipt_sha256':job['result']['receipt_sha256'],
            'known_input_tokens':input_tokens,'known_output_tokens':output_tokens,
            'usage_unknown_requests':unknown,'full_local_attempt_seconds':receipt.get('elapsed_seconds'),
            'application_first_answer_sse_ms':receipt.get('application_answer_timing',{}).get('application_first_answer_sse_ms')}


def main():
    run=Path(sys.argv[1])
    pilot=run/'descendant-pilot'
    authority=json.loads((pilot/'authority.json').read_bytes())
    all_jobs=Jobs(run/'events.sqlite').list()
    jobs={job['job_id']:job for job in all_jobs}
    child=[job for job in all_jobs if job['identity']['experiment_id']=='f5-dev60-native-descendant-pilot']
    rows=[]
    for pair in authority['pairs']:
        qid=pair['qid']
        parent=jobs[pair['parent_job_id']]
        parent_grade=jobs[pair['parent_grade_job_id']]['result']['verdict']
        qa=next((job for job in child if job['kind']=='qa' and job['identity']['qid']==qid),None)
        grade=next((job for job in child if job['kind']=='judge' and job['identity']['qid']==qid),None)
        child_grade=grade['result']['verdict'] if grade and grade['status']=='DONE' else None
        parent_metrics,child_metrics=observed_qa(parent),observed_qa(qa)
        matching=bool(parent_metrics and child_metrics and
                      parent_metrics['retrieval_deadline_seconds']==child_metrics['retrieval_deadline_seconds']==50)
        rows.append({'qid':qid,'parent_grade':parent_grade,'child_grade':child_grade,
                     'same_profile':matching,'parent':parent_metrics,'child':child_metrics,
                     'delta':GRADES[child_grade]-GRADES[parent_grade] if matching and child_grade in GRADES else None})
    valid=[row for row in rows if row['delta'] is not None]
    wins=sum(row['delta']>0 for row in valid)
    losses=sum(row['delta']<0 for row in valid)
    output={'status':'MATCHED_RUNTIME_PILOT','valid_pairs':len(valid),'wins':wins,'losses':losses,
            'ties':len(valid)-wins-losses,'rows':rows,
            'stage_gain_established':False}
    with (pilot/'pilot-comparison.json').open('x',encoding='utf-8') as file:
        json.dump(output,file,ensure_ascii=False,indent=2)
    print(json.dumps({key:value for key,value in output.items() if key!='rows'}))


if __name__=='__main__':
    main()
