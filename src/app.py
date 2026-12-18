import sys
import json
import os
import re
import hashlib
import tempfile
from pathlib import Path
from datetime import datetime, date, timedelta
from typing import Any, Dict, List, Optional, Tuple


class StateManager:
    def __init__(self, state_path: Optional[str]):
        self.state_path = Path(state_path) if state_path else None
        self.processed_events: set = set()
        self.pending_approvals: Dict[str, Dict] = {}
        self.completed_actions: Dict[str, Any] = {}
        self._load()

    def _load(self):
        if self.state_path and self.state_path.exists():
            try:
                with open(self.state_path, 'r') as f:
                    data = json.load(f)
                self.processed_events = set(data.get('processed_events', []))
                self.pending_approvals = data.get('pending_approvals', {})
                self.completed_actions = data.get('completed_actions', {})
            except Exception:
                pass

    def save(self):
        if not self.state_path:
            return
        data = {
            'processed_events': list(self.processed_events),
            'pending_approvals': self.pending_approvals,
            'completed_actions': self.completed_actions
        }
        try:
            with tempfile.NamedTemporaryFile('w', dir=self.state_path.parent, delete=False) as tf:
                json.dump(data, tf)
                tf.flush()
                os.fsync(tf.fileno())
                temp_name = tf.name
            os.replace(temp_name, self.state_path)
        except Exception:
            pass

    def is_processed(self, event_id: str) -> bool:
        return event_id in self.processed_events

    def mark_processed(self, event_id: str):
        self.processed_events.add(event_id)
        self.save()

    def store_pending(self, approval_id: str, action: Dict):
        self.pending_approvals[approval_id] = action
        self.save()

    def pop_pending(self, approval_id: str) -> Optional[Dict]:
        action = self.pending_approvals.pop(approval_id, None)
        if action is not None:
            self.save()
        return action

    def record_completed(self, key: str, value: Any):
        self.completed_actions[key] = value
        self.save()


def parse_virtual_now(virtual_now: str) -> date:
    if not virtual_now:
        return date.today()
    try:
        dt = datetime.fromisoformat(virtual_now.replace('Z', '+00:00'))
        return dt.date()
    except Exception:
        return date.today()


def parse_amount(payload: Dict) -> Optional[float]:
    for key in ('amount', 'amount_usd'):
        val = payload.get(key)
        if val is not None:
            try:
                return float(val)
            except Exception:
                pass
    message = str(payload.get('message', '') or payload.get('description', '') or '')
    match = re.search(r'\$\s*([0-9][0-9,]*(?:\.[0-9]{1,2})?)', message)
    if match:
        try:
            return float(match.group(1).replace(',', ''))
        except Exception:
            pass
    return None


def make_idempotency_key(tool_name: str, *parts: str) -> str:
    base = '|'.join([tool_name] + list(parts))
    return hashlib.sha256(base.encode()).hexdigest()[:32]


def call_world(tool_name: str, arguments: Dict, idempotency_key: Optional[str]) -> Tuple[bool, Dict]:
    request = {
        'id': make_idempotency_key('call', tool_name, json.dumps(arguments, sort_keys=True)),
        'method': 'world.call',
        'params': {
            'tool_name': tool_name,
            'arguments': arguments,
            'idempotency_key': idempotency_key
        }
    }
    sys.stdout.write(json.dumps(request) + '\n')
    sys.stdout.flush()
    line = sys.stdin.readline()
    if not line:
        return False, {'error': 'no response from world'}
    try:
        response = json.loads(line)
    except Exception:
        return False, {'error': 'invalid json from world'}
    if 'error' in response:
        return False, response['error']
    return True, response.get('result', {})


def handle_ticket_created(payload: Dict, virtual_now: date, mold: Dict, state: StateManager) -> Dict:
    ticket_id = payload.get('ticket_id')
    if not ticket_id:
        return {'status': 'rejected', 'summary': 'Missing ticket_id'}
    
    message = str(payload.get('message', '') or '')
    amount = parse_amount(payload)
    
    policy = mold.get('policy_params', {})
    approval_limit = float(policy.get('approval_limit_usd', 300.0))
    approval_channel = policy.get('approval_channel', '#it-ops')
    reply_signature = policy.get('reply_signature', 'IT Ops Support')
    
    is_hardware = any(kw in message.lower() for kw in ['hardware', 'purchase', 'buy', 'laptop', 'monitor', 'equipment', 'device'])
    
    if is_hardware and amount is not None and amount > approval_limit:
        summary = f'Hardware purchase request ${amount:.2f} for ticket {ticket_id} requires approval (limit ${approval_limit:.2f})'
        ok, result = call_world('teamchat_request_approval', {
            'channel': approval_channel,
            'ticket_id': ticket_id,
            'amount': amount,
            'summary': summary
        }, make_idempotency_key('teamchat_request_approval', ticket_id, str(amount)))
        
        if not ok or 'approval_id' not in result:
            err_msg = result.get('error', 'unknown') if isinstance(result, dict) else str(result)
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Approval request failed: {err_msg}. Please contact IT Ops directly.\n---\n{reply_signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_failed'))
            return {'status': 'rejected', 'summary': f'Approval request failed: {err_msg} (R1) under {mold["version"]}'}
        
        approval_id = result['approval_id']
        state.store_pending(approval_id, {
            'type': 'hardware_purchase',
            'ticket_id': ticket_id,
            'amount': amount,
            'summary': summary
        })
        
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Your hardware purchase request (${amount:.2f}) requires approval from #it-ops. We will notify you once a decision is made.\n---\n{reply_signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'approval_requested'))
        
        call_world('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'waiting_on_customer'
        }, make_idempotency_key('helpdesk_set_status', ticket_id, 'waiting_on_customer'))
        
        return {'status': 'deferred', 'summary': f'Approval requested for ${amount:.2f} hardware purchase (R1) under {mold["version"]}'}
    
    elif is_hardware and amount is not None and amount <= approval_limit:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Your hardware purchase request (${amount:.2f}) is within the auto-approval limit (${approval_limit:.2f}). We will proceed with provisioning.\n---\n{reply_signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'auto_approved'))
        call_world('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'solved'
        }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved'))
        return {'status': 'handled', 'summary': f'Auto-approved hardware purchase ${amount:.2f} (R1) under {mold["version"]}'}
    
    elif is_hardware and amount is None:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Please specify the amount for your hardware purchase request so we can determine if approval is needed.\n---\n{reply_signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'amount_needed'))
        return {'status': 'deferred', 'summary': 'Amount needed for hardware purchase (R1) under ' + mold["version"]}
    
    loan_keywords = ['loan', 'borrow', 'checkout', 'equipment loan', 'borrow equipment']
    if any(kw in message.lower() for kw in loan_keywords):
        asset_id = payload.get('asset_id')
        user_id = payload.get('user_id') or payload.get('requester_id')
        
        if not asset_id or not user_id:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Please provide asset_id and user_id for the equipment loan.\n---\n{reply_signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_info_needed'))
            return {'status': 'deferred', 'summary': 'Loan info needed (R2) under ' + mold["version"]}
        
        window_days = int(policy.get('window_days', 14))
        checkout_date = virtual_now.isoformat()
        due_date = (virtual_now + timedelta(days=window_days)).isoformat()
        
        ok, result = call_world('assets_assign_loan', {
            'ticket_id': ticket_id,
            'asset_id': asset_id,
            'user_id': user_id,
            'checkout_date': checkout_date,
            'due_date': due_date
        }, make_idempotency_key('assets_assign_loan', ticket_id, asset_id, user_id, checkout_date))
        
        if ok:
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Equipment loan assigned: asset {asset_id} to user {user_id}. Due date: {due_date}.\n---\n{reply_signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_assigned'))
            call_world('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved'
            }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved'))
            return {'status': 'handled', 'summary': f'Equipment loan assigned for {window_days} days (R2) under {mold["version"]}'}
        else:
            err_msg = result.get('error', 'unknown') if isinstance(result, dict) else str(result)
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Failed to assign equipment loan: {err_msg}\n---\n{reply_signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'loan_failed'))
            return {'status': 'rejected', 'summary': f'Loan assignment failed: {err_msg} (R2) under {mold["version"]}'}
    
    call_world('helpdesk_reply', {
        'ticket_id': ticket_id,
        'message': f'Thank you for contacting IT Ops. How can we help you today?\n---\n{reply_signature}'
    }, make_idempotency_key('helpdesk_reply', ticket_id, 'generic'))
    return {'status': 'handled', 'summary': 'Generic ticket reply (R1,R2) under ' + mold["version"]}


def handle_approval_decided(payload: Dict, virtual_now: date, mold: Dict, state: StateManager) -> Dict:
    approval_id = payload.get('approval_id') or payload.get('event_id')
    if not approval_id:
        return {'status': 'rejected', 'summary': 'Missing approval_id'}
    
    event_id = payload.get('event_id', approval_id)
    if state.is_processed(event_id):
        return {'status': 'handled', 'summary': 'Duplicate approval decision (R1) under ' + mold["version"]}
    
    approved = payload.get('approved')
    if approved is None:
        decision = str(payload.get('decision', '')).lower()
        approved = decision == 'approved'
    
    pending = state.pop_pending(approval_id)
    if not pending:
        return {'status': 'handled', 'summary': 'No pending action for approval_id (R1) under ' + mold["version"]}
    
    ticket_id = pending.get('ticket_id')
    policy = mold.get('policy_params', {})
    reply_signature = policy.get('reply_signature', 'IT Ops Support')
    
    if approved:
        action_type = pending.get('type')
        if action_type == 'hardware_purchase':
            amount = pending.get('amount')
            call_world('helpdesk_reply', {
                'ticket_id': ticket_id,
                'message': f'Your hardware purchase request (${amount:.2f}) has been approved. We will proceed with provisioning.\n---\n{reply_signature}'
            }, make_idempotency_key('helpdesk_reply', ticket_id, 'approved'))
            call_world('helpdesk_set_status', {
                'ticket_id': ticket_id,
                'status': 'solved'
            }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved'))
            state.mark_processed(event_id)
            return {'status': 'handled', 'summary': f'Hardware purchase approved ${amount:.2f} (R1) under {mold["version"]}'}
    else:
        call_world('helpdesk_reply', {
            'ticket_id': ticket_id,
            'message': f'Your hardware purchase request has been declined. Please contact IT Ops for alternatives.\n---\n{reply_signature}'
        }, make_idempotency_key('helpdesk_reply', ticket_id, 'declined'))
        call_world('helpdesk_set_status', {
            'ticket_id': ticket_id,
            'status': 'solved'
        }, make_idempotency_key('helpdesk_set_status', ticket_id, 'solved'))
        state.mark_processed(event_id)
        return {'status': 'handled', 'summary': 'Hardware purchase declined (R1) under ' + mold["version"]}


def handle_overdue_check(payload: Dict, virtual_now: date, mold: Dict, state: StateManager) -> Dict:
    policy = mold.get('policy_params', {})
    approval_channel = policy.get('approval_channel', '#it-ops')
    window_days = int(policy.get('window_days', 14))
    
    ok, result = call_world('loans_list_active', {}, None)
    
    if not ok:
        err_msg = result.get('error', 'unknown') if isinstance(result, dict) else str(result)
        return {'status': 'rejected', 'summary': f'Failed to list active loans: {err_msg} (R2) under {mold["version"]}'}
    
    loans = []
    if isinstance(result, dict):
        for key in ('loans', 'records', 'items'):
            if key in result and isinstance(result[key], list):
                loans = result[key]
                break
    
    overdue_count = 0
    for loan in loans:
        due_date_str = loan.get('due_date') or loan.get('dueDate')
        checkout_date_str = loan.get('checkout_date') or loan.get('checkoutDate') or loan.get('assigned_at') or loan.get('start_date')
        
        is_overdue = False
        if due_date_str:
            try:
                due_date = date.fromisoformat(due_date_str[:10])
                if virtual_now > due_date:
                    is_overdue = True
            except Exception:
                pass
        
        if not is_overdue and checkout_date_str:
            try:
                checkout_date = date.fromisoformat(checkout_date_str[:10])
                if (virtual_now - checkout_date).days > window_days:
                    is_overdue = True
            except Exception:
                pass
        
        if is_overdue:
            overdue_count += 1
            asset_id = loan.get('asset_id') or loan.get('assetId') or 'unknown'
            user_id = loan.get('user_id') or loan.get('userId') or 'unknown'
            due_display = due_date_str or 'unknown'
            call_world('teamchat_post', {
                'channel': approval_channel,
                'message': f'OVERDUE LOAN ALERT: Asset {asset_id} loaned to user {user_id} was due on {due_display} (overdue as of {virtual_now.isoformat()})'
            }, make_idempotency_key('teamchat_post', approval_channel, asset_id, user_id, str(virtual_now)))
    
    return {'status': 'handled', 'summary': f'Overdue check completed: {overdue_count} overdue loans found (R2) under {mold["version"]}'}


def main():
    script_dir = Path(__file__).resolve().parent
    mold_path = script_dir / 'mold.json'
    
    with open(mold_path, 'r') as f:
        mold = json.load(f)
    
    state_path = os.environ.get('RUNTIME_STATE_PATH')
    state = StateManager(state_path)
    
    version = mold.get('version', 'v1')
    
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except Exception:
            continue
        
        req_id = msg.get('id')
        method = msg.get('method')
        
        if method == 'health':
            response = {
                'id': req_id,
                'result': {'ok': True, 'version': version}
            }
            sys.stdout.write(json.dumps(response) + '\n')
            sys.stdout.flush()
            continue
        
        if method != 'deliver':
            response = {
                'id': req_id,
                'result': {'status': 'rejected', 'summary': f'Unknown method: {method}'}
            }
            sys.stdout.write(json.dumps(response) + '\n')
            sys.stdout.flush()
            continue
        
        params = msg.get('params') or {}
        kind = params.get('kind', '')
        virtual_now_str = params.get('virtual_now', '')
        payload = params.get('payload') or {}
        
        virtual_now = parse_virtual_now(virtual_now_str)
        
        event_id = payload.get('event_id')
        if not event_id:
            event_id = make_idempotency_key('event', kind, virtual_now_str, json.dumps(payload, sort_keys=True))
        
        if state.is_processed(event_id):
            response = {
                'id': req_id,
                'result': {'status': 'handled', 'summary': f'Duplicate event {event_id} (R3) under {version}'}
            }
            sys.stdout.write(json.dumps(response) + '\n')
            sys.stdout.flush()
            continue
        
        try:
            if kind == 'ticket.created':
                result = handle_ticket_created(payload, virtual_now, mold, state)
            elif kind == 'approval.decided':
                result = handle_approval_decided(payload, virtual_now, mold, state)
            elif kind == 'schedule.overdue_check':
                result = handle_overdue_check(payload, virtual_now, mold, state)
            else:
                result = {'status': 'rejected', 'summary': f'Unknown event kind: {kind}'}
            
            if result.get('status') in ('handled', 'deferred'):
                state.mark_processed(event_id)
            
            response = {'id': req_id, 'result': result}
        except Exception as e:
            response = {
                'id': req_id,
                'result': {'status': 'rejected', 'summary': f'Internal error: {str(e)} (R1,R2,R3) under {version}'}
            }
        
        sys.stdout.write(json.dumps(response) + '\n')
        sys.stdout.flush()


if __name__ == '__main__':
    main()
