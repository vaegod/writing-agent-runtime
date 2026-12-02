import json
from types import SimpleNamespace
from test_v2_runtime import setup,response
from test_v2_quality import new_job
from agent_runtime.v2.workflow_review import reconcile_verification_issues


def test_changed_chapter_cannot_borrow_its_old_office_scene_judgment(setup):
    store,settings=setup
    old_quote='旧稿中，他在远处的办公室想起往事。'
    current_text='我坐在咖啡馆窗边。\n手机上的财经新闻只提到了股价。'
    def transport(profile,messages,output,json_mode,task):
        p=json.loads(messages[-1]['content'])
        assert task=='issue_adjudicate'
        assert p['待核验指控'][0]['quote']=='我坐在咖啡馆窗边。'
        assert old_quote not in json.dumps(p,ensure_ascii=False)
        return response(json.dumps(dict(decisions=[dict(id=i['id'],disposition='dismissed',
            reason='当前只剩主角亲历和公开新闻，不存在所称的办公室私事',
            evidence=[dict(chapter=1,paragraph=2)]) for i in p['待核验指控']])))
    gateway,book,job=new_job(store,settings,transport,1)
    with store.tx() as db:
        b=store.get('books',book['id'],db)
        b['plan']=dict(chapters=[dict(number=1,goal='主角亲历',target_chars=len(current_text))])
        rev=store.revision(db,b,[dict(number=1,text=current_text,complete=True)],[],source='fixture',complete=True)
    store.update_job(job['id'],revision=rev['id'],stage='review',workflow='review_revise_accept')
    job=store.get('jobs',job['id'])
    target=dict(id='old',chapter=1,paragraph=1,quote=old_quote,category='视角',defect_type='pov_leak',
        status='confirmed',origin='model',reason='声称当前仍有办公室私事',revision='old_revision',
        adjudication=dict(valid=True,disposition='confirmed',evidence=[dict(chapter=1,paragraph=1,quote=old_quote)]))
    checked=dict(issue_id='old',chapter=1,paragraph=1,status='unresolved',quote='我坐在咖啡馆窗边。',reason='仍有办公室私事')
    issues,verifications,judgments=reconcile_verification_issues(SimpleNamespace(store=store,gateway=gateway),
        job,store.get('books',book['id']),rev,[],[target],[checked],'current-test')
    assert verifications[0]['status']=='dismissed'
    assert judgments[0]['revision']==rev['id'] and issues[0]['adjudication']['revision']==rev['id']
    assert store.get('revisions',rev['id'])['chapters'][0]['text']==current_text
