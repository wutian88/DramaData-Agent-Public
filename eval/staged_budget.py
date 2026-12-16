"""Same-ledger, finite evidence-stage authorization. No dev halt release.

Trusted declarations must be supplied from reviewed source/config, not copied
from the spending ledger. This prevents accidental ledger edits, not an owner
rewriting both declarations and code. No automatic authorization or retries.
"""
import hashlib,json,time,copy
from eval.live_budget import BudgetGate,BudgetStopped


def authorization_digest(records):
    return hashlib.sha256(json.dumps(records,sort_keys=True,separators=(',',':')).encode()).hexdigest()


def validate_authorizations(records):
    if not isinstance(records,list) or not records:raise BudgetStopped('Missing authorization declarations')
    ids=set()
    for a in records:
        required={'id','stage','requests','tokens','model','endpoint','authorized_by','authorized_at','condition'}
        if not isinstance(a,dict) or set(a)!=required:raise BudgetStopped('Invalid authorization schema')
        if any(not isinstance(a[k],str) or not a[k] for k in ('id','model','endpoint','authorized_by','authorized_at')):raise BudgetStopped('Invalid authorization identity')
        if a['id'] in ids:raise BudgetStopped('Duplicate authorization')
        ids.add(a['id'])
        if type(a['requests']) is not int or type(a['tokens']) is not int or a['requests']<=0 or a['tokens']<=0:raise BudgetStopped('Invalid finite allowance')
        if (a['stage'],a['condition']) not in (('evidence',None),('dev','tier1_verified')):raise BudgetStopped('Unsupported authorization stage')


def append_authorizations(path,records):
    validate_authorizations(records)
    gate=BudgetGate(None,path,max_requests=20,max_tokens=20000)
    with gate._lock():
        state=gate.state()
        if state.get('authorizations'):raise BudgetStopped('Authorizations already appended; never silently replace')
        state['authorizations']=copy.deepcopy(records)
        state['authorization_digest']=authorization_digest(records)
        state['authorization_events']=[dict(type='authorization_appended',time=time.time(),digest=authorization_digest(records))]
        gate._write(state)


class StagedBudgetGate(BudgetGate):
    def __init__(self,model,path,*,stage,trusted_authorizations,output_reservation=4096):
        validate_authorizations(trusted_authorizations)
        self.stage=stage;self.trusted=copy.deepcopy(trusted_authorizations)
        if stage not in ('evidence','dev'):raise BudgetStopped('Unsupported stage')
        super().__init__(model,path,max_requests=20,max_tokens=20000,output_reservation=output_reservation)

    def state(self):
        s=super().state()
        actual=s.get('authorizations')
        if actual!=self.trusted or s.get('authorization_digest')!=authorization_digest(self.trusted):raise BudgetStopped('Missing or altered authorization')
        if s['known_tokens']!=sum(c.get('tokens',0) for c in s['calls'] if c['status']=='known'):raise BudgetStopped('Ledger usage mismatch')
        return s

    def allowance(self):
        if self.stage=='evidence' and getattr(self.model,'enable_thinking',None) is not False:raise BudgetStopped('Evidence requires explicit enable_thinking=false')
        matches=[a for a in self.trusted if a['stage']==self.stage]
        if len(matches)!=1:raise BudgetStopped('Stage requires exactly one reviewed authorization')
        a=matches[0]
        if a['model']!=self.model.model or a['endpoint'].rstrip('/')!=self.model.base.rstrip('/'):raise BudgetStopped('Model/endpoint differs from authorization')
        # Conditional dev declaration is recorded, but never available merely
        # because it exists. Evidence verification/release is a separate gate.
        if a['condition'] is not None:raise BudgetStopped('Tier1 evidence not verified; dev remains halted')
        return a

    def call_context(self):
        a=self.allowance()
        return dict(stage=self.stage,purpose='evidence',authorization_id=a['id'],model=self.model.model,endpoint=self.model.base)

    def check_prompt(self,prompt,state=None):
        s=self.state() if state is None else state;a=self.allowance()
        if any(c['status']!='known' for c in s['calls']):raise BudgetStopped('Unknown/pending usage blocks all stages')
        halt=s.get('halt_reason')
        # allowance() currently rejects dev before this point. Keep the explicit
        # evidence restriction as defense if a future release path is added;
        # tests prove dev never reaches transport under any old halt value.
        if halt and not (self.stage=='evidence' and halt=='thinking_disabled_not_verified'):raise BudgetStopped('Only evidence may bypass the unverified-thinking halt')
        if any(c.get('observed_reasoning_tokens',0) not in (None,0) for c in s['calls'] if c.get('stage')=='evidence'):raise BudgetStopped('Nonzero reasoning observed; evidence stage halted')
        calls=[c for c in s['calls'] if c.get('authorization_id')==a['id']]
        reserved=self.reservation(prompt)
        if len(calls)>=a['requests'] or sum(c.get('tokens',0) for c in calls)+reserved>a['tokens']:raise BudgetStopped('Evidence stage finite allowance exhausted')
        # Inactive conditional grants are excluded from available totals.
        active=[x for x in self.trusted if x['condition'] is None]
        if len(s['calls'])>=20+sum(x['requests'] for x in active) or s['known_tokens']+reserved>20000+sum(x['tokens'] for x in active):raise BudgetStopped('Total authorized allowance exhausted')
        return reserved

    def preview(self,prompts):
        s=self.state();a=self.allowance();calls=[c for c in s['calls'] if c.get('authorization_id')==a['id']]
        reservations=[self.reservation(p) for p in prompts]
        left=a['tokens']-sum(c.get('tokens',0) for c in calls)
        remaining=a['requests']-len(calls)
        try:
            for p in prompts:self.check_prompt(p,s)
            blocked=False
        except BudgetStopped:blocked=True
        return dict(stage=self.stage,remaining_request_cap=remaining,remaining_known_token_budget=left,planned_requests=len(prompts),reservation_tokens=reservations,whole_batch_fits=not blocked and len(prompts)<=remaining and sum(reservations)<=left,first_call_fits=not blocked and bool(prompts),conditional_dev_enabled=False)
