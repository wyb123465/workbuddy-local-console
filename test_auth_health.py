import io
import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import patch
import auth_health as health
import service_shutdown
import os


class HealthTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        (self.base / 'pool').mkdir()
        self.path = self.base / 'pool/workbuddy.json'
        self.credential = {'edition':'cn','auth':{'accessToken':'old-secret','refreshToken':'refresh-secret','expiresAt':100},'account':{}}
        self.path.write_text(json.dumps(self.credential))

    def test_expired_token_rotates_atomically_and_no_secrets_in_status(self):
        with patch.object(health,'refresh_request',return_value={'accessToken':'new-secret','refreshToken':'rotated','expiresIn':3600}):
            result=health.maintain(self.base,['workbuddy.json'],now=1000)
        self.assertEqual(result['workbuddy.json']['status'],'ready')
        self.assertEqual(json.loads(self.path.read_text())['auth']['accessToken'],'new-secret')
        state=(self.base/'auth-health-state.json').read_text(encoding='utf-8')
        self.assertNotIn('new-secret',state)
        self.assertNotIn('refresh-secret',state)

    def test_401_pauses_until_credential_changes(self):
        error=urllib.error.HTTPError('https://example.invalid',401,'unauthorized',{},io.BytesIO())
        with patch.object(health,'refresh_request',side_effect=error) as refresh:
            health.maintain(self.base,['workbuddy.json'],now=1000)
            health.maintain(self.base,['workbuddy.json'],now=2000)
            self.assertEqual(refresh.call_count,1)
        self.assertTrue(health.blocked(self.base,'workbuddy.json'))
        self.credential['auth']['accessToken']='new-login'
        self.credential['auth']['expiresAt']=9999999999
        self.path.write_text(json.dumps(self.credential))
        self.assertFalse(health.blocked(self.base,'workbuddy.json'))

    def test_network_failure_preserves_credentials_and_backs_off(self):
        before=self.path.read_bytes()
        with patch.object(health,'refresh_request',side_effect=OSError('offline')) as refresh:
            health.maintain(self.base,['workbuddy.json'],now=1000)
            health.maintain(self.base,['workbuddy.json'],now=1100)
            self.assertEqual(refresh.call_count,1)
        self.assertEqual(self.path.read_bytes(),before)
        self.assertEqual(health.status(self.base,'workbuddy.json')['status'],'retry_later')

    def test_gateway_update_during_refresh_is_not_overwritten(self):
        def rotate(_):
            updated=json.loads(self.path.read_text());updated['auth']['accessToken']='gateway-token'
            self.path.write_text(json.dumps(updated))
            return {'accessToken':'stale-refresh','expiresIn':3600}
        with patch.object(health,'refresh_request',side_effect=rotate):
            health.maintain(self.base,['workbuddy.json'],now=1000)
        self.assertEqual(json.loads(self.path.read_text())['auth']['accessToken'],'gateway-token')

    def test_refresh_401_mark_triggers_even_before_expiry(self):
        self.credential['auth']['expiresAt']=9999999999
        self.path.write_text(json.dumps(self.credential))
        health.mark_unauthorized(self.base,'workbuddy.json')
        with patch.object(health,'refresh_request',return_value={'accessToken':'valid','expiresIn':3600}) as refresh:
            health.maintain(self.base,['workbuddy.json'])
            refresh.assert_called_once()

    def test_shutdown_request_only_targets_exact_process(self):
        service_shutdown.request(self.base,'scheduler',os.getpid()+1)
        self.assertFalse(service_shutdown.requested(self.base,'scheduler'))
        service_shutdown.request(self.base,'scheduler',os.getpid())
        self.assertTrue(service_shutdown.requested(self.base,'scheduler'))
        self.assertFalse(service_shutdown.requested(self.base,'scheduler'))


if __name__=='__main__':unittest.main()
