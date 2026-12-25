import urllib.error
import pytest
from livestack_node.heartbeat_renewal import renew


class Clock:
    def __init__(self): self.now=0.;self.sleeps=[]
    def monotonic(self): return self.now
    def sleep(self,seconds): self.sleeps.append(seconds);self.now+=seconds


def test_ambiguous_timeout_retries_within_old_acknowledged_lifetime():
    c=Clock();calls=[]
    def post(url,body):
        calls.append(c.now);c.now+=5
        if len(calls)==1:raise TimeoutError('late broker')
        return {'ok':True}
    result,deadline=renew(post,'http://broker/lease/owned/heartbeat',120,monotonic=c.monotonic,sleep=c.sleep)
    assert result['ok'] and calls==[0.,6.] and deadline==126.


def test_initial_heartbeat_cannot_retry_without_acknowledged_lease():
    c=Clock();calls=[]
    def post(*args):calls.append(1);raise TimeoutError('initial')
    with pytest.raises(TimeoutError):renew(post,'heartbeat',None,monotonic=c.monotonic,sleep=c.sleep)
    assert len(calls)==1 and not c.sleeps


def test_repeated_transport_failure_stops_within_bounded_retry_budget():
    c=Clock();calls=[]
    def post(*args):calls.append(c.now);c.now+=5;raise ConnectionResetError('transport')
    with pytest.raises(ConnectionResetError):renew(post,'heartbeat',120,monotonic=c.monotonic,sleep=c.sleep)
    assert calls==[0.,6.,12.] and c.now==17.


def test_expiry_guard_never_uses_remote_success_as_permission_to_cross_old_deadline():
    c=Clock();c.now=110.;calls=[]
    def post(*args):calls.append(1);return {'ok':True}
    with pytest.raises(TimeoutError,match='lifetime'):renew(post,'heartbeat',120,monotonic=c.monotonic,sleep=c.sleep)
    assert not calls


def test_explicit_refusal_is_not_retried():
    c=Clock();calls=[]
    def post(*args):calls.append(1);return {'ok':False}
    result,deadline=renew(post,'heartbeat',120,monotonic=c.monotonic,sleep=c.sleep)
    assert result=={'ok':False} and deadline==120 and len(calls)==1 and not c.sleeps


def test_http_error_response_is_not_retried():
    c=Clock();calls=[]
    def post(*args):calls.append(1);raise urllib.error.HTTPError('http://broker',503,'error',{},None)
    with pytest.raises(urllib.error.HTTPError):renew(post,'heartbeat',120,monotonic=c.monotonic,sleep=c.sleep)
    assert len(calls)==1 and not c.sleeps


def test_acknowledged_deadline_uses_request_start_not_late_response():
    c=Clock()
    def post(*args):c.now+=4;return {'ok':True}
    _,deadline=renew(post,'heartbeat',None,monotonic=c.monotonic,sleep=c.sleep)
    assert deadline==120 and c.now==4


def test_cancellation_during_transport_failure_stops_retry():
    c=Clock();stopped=[]
    def post(*args):stopped.append(True);raise TimeoutError('late')
    with pytest.raises(InterruptedError):renew(post,'heartbeat',120,cancelled=lambda:bool(stopped),monotonic=c.monotonic,sleep=c.sleep)
    assert not c.sleeps
