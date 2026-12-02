"""Regression checks for production defects exposed by the benchmark."""

from agent_runtime.v2.control import pov_leads
from agent_runtime.v2.quality import automatic_issue


def test_pronoun_narrator_name_must_not_create_self_shift_lead():
    revision=dict(id='r',chapters=[dict(number=1,text='我站在妹妹旁边，看着她收好信封。')])
    book=dict(brief=dict(pov='第一人称'),plan=dict(characters=[],narrator_name='我'))
    assert pov_leads(revision,book)==[]


def test_same_occurrence_cannot_authorize_replay_repair():
    quote='我把黄铜钥匙放进蓝色信封，交给妹妹保管。'
    issue=dict(category='重复',defect_type='replayed_event',chapter=1,paragraph=1,quote=quote,
        reason='第一章结尾与开头文字完全一致，导致首尾循环，未推进情节。',
        related_evidence=[dict(chapter=1,paragraph=1,quote=quote)])
    assert not automatic_issue(issue)
