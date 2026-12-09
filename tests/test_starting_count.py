"""Starting count workspace authorization; receiver arithmetic is covered by test_hardware."""
from unittest.mock import patch
from types import SimpleNamespace
import test_workspace_access as access
import unittest


class StartingCountTests(unittest.TestCase):
    setUp = access.WorkspaceAccessTests.setUp
    tearDown = access.WorkspaceAccessTests.tearDown
    request = access.WorkspaceAccessTests.request
    setup_account = access.WorkspaceAccessTests.setup_account

    def test_login_and_local_origin_required_before_forwarding(self):
        with patch('occupancy_counter.ui.sensors.set_starting_count') as forward:
            self.assertEqual(self.request('/api/starting-count', {'count': 3})[0], 401)
            self.setup_account()
            self.assertEqual(self.request('/api/starting-count', {'count': 3}, headers={'Origin':'https://unrelated.example'})[0],403)
            with patch('occupancy_counter.ui.tablepulse.ipaddress.ip_address', return_value=SimpleNamespace(is_loopback=False)):
                self.assertEqual(self.request('/api/starting-count', {'count': 3})[0],403)
            forward.assert_not_called()

    def test_signed_in_operator_can_set_zero_and_receives_backend_errors(self):
        self.setup_account()
        from occupancy_counter.hardware.store import APIError
        with patch('occupancy_counter.ui.sensors.set_starting_count',return_value={'ok':True,'count':0}) as forward:
            code,data,_=self.request('/api/starting-count',{'room_id':'room-1','count':0})
            self.assertEqual(code,200);self.assertEqual(data['count'],0)
            self.assertEqual(forward.call_args.args[1],{'room_id':'room-1','count':0})
        with patch('occupancy_counter.ui.sensors.set_starting_count',side_effect=APIError('Wait for buffered events.',409)):
            code,data,_=self.request('/api/starting-count',{'room_id':'room-1','count':3})
            self.assertEqual(code,409);self.assertIn('buffered',data['error'])


if __name__=='__main__':unittest.main()
