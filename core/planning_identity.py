from .status import input_revision_id


def journal_scope(job, child):
    from .run_scope import read_run_scope
    scope = read_run_scope(job)
    if child not in scope['selected_children']:raise ValueError('Planning child is outside RunScope')
    from .job import load_job
    config=load_job(job)
    owner={key:config[key] for key in ('created_at','seed_asin','category_id','marketplace')}
    return input_revision_id({'job':owner, 'child':child, 'sources':scope['selected_sources'][child]})
